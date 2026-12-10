#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
sowa-mcp: read-only MCP server for debugging Platform V SOWA.

Single file, Python 3.6+ standard library only (RHEL/SberLinux 8 platform-python
is 3.6). Nothing is ever written, executed or reconfigured: the server only reads
files and directories under an allowlist of roots and, optionally, sends
"GET /status" to the local status interface of a profile.

Protocols:
  * MCP 2026-07-28 (stateless): server/discover, tools/list, tools/call;
    version and clientCapabilities are taken from params._meta of every request.
  * MCP 2025-11-25 / 2025-06-18 / 2025-03-26 / 2024-11-05 for clients that still
    send initialize (Cursor, Claude Desktop, MCP Inspector). No session is kept.

Transports:
  * stdio (default): newline-delimited JSON-RPC on stdin/stdout.
  * Streamable HTTP: POST only, JSON responses, no SSE, no sessions.

Default roots (SOWA 6.1 mount points, see the administration and developer guides):
  /sowa              /sowa/<profile>/{system,services,common,public}  generated profile
                     /sowa/profile_storage/custom/<profile>/           profile resources
                     /sowa/profile_storage/storage/settings.yml        configurator timeouts
                     /sowa/backup/<profile>/                           config backups
  /sowalogs          sowa-config.log, sowa-nginx.log, sowa-mds.log     global logs
                     <profile>/system/main_error.log                   profile log
                     <profile>/services/<type>/<id>_access.log|_error.log|_mds.log
                     <profile>/services/<type>/<id>/<stage>/<request_id>.log   EVH logs
                     <profile>/services/<type>/<id>_mds/...            ModSecurity audit
  /sowarun           /sowarun/<profile>/  temp files, pid files, unix sockets
  /usr/local/sowa    installed product

/sowa/<profile>/cert/private and any file containing a PEM private key are never
returned.

Examples:
  python3 sowa_mcp.py                                   # stdio
  python3 sowa_mcp.py --http --port 8765                # http://127.0.0.1:8765/mcp
  SOWA_MCP_TOKEN=secret python3 sowa_mcp.py --http --host 0.0.0.0
  python3 sowa_mcp.py --extra-root /home/sowacfg/proxies --no-status
  python3 sowa_mcp.py --self-test
"""

import argparse
import base64
import collections
import fnmatch
import gzip
import io
import json
import os
import re
import socket
import stat
import sys
import threading
import time
import traceback

try:
    from http.server import BaseHTTPRequestHandler, HTTPServer
    from socketserver import ThreadingMixIn
except ImportError:  # pragma: no cover
    print("Python 3 is required", file=sys.stderr)
    sys.exit(1)

SERVER_NAME = "sowa-mcp"
SERVER_VERSION = "1.1.0"

PROTOCOL_2026 = "2026-07-28"
STATELESS_VERSIONS = [PROTOCOL_2026]
LEGACY_VERSIONS = ["2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05"]

META_VERSION = "io.modelcontextprotocol/protocolVersion"
META_CLIENT_INFO = "io.modelcontextprotocol/clientInfo"
META_CLIENT_CAPS = "io.modelcontextprotocol/clientCapabilities"
META_SERVER_INFO = "io.modelcontextprotocol/serverInfo"

ERR_PARSE = -32700
ERR_INVALID_REQUEST = -32600
ERR_METHOD_NOT_FOUND = -32601
ERR_INVALID_PARAMS = -32602
ERR_INTERNAL = -32603
ERR_HEADER_MISMATCH = -32020
ERR_UNSUPPORTED_VERSION = -32022

MAX_BODY_BYTES = 1024 * 1024

DENY_NAME_GLOBS = [
    "*.key", "*.p12", "*.pfx", "*.jks", "*.keystore", "*.truststore",
    "*.kdb", "*.sth", "*.p8", "*.der", "id_rsa*", "id_ecdsa*", "id_ed25519*",
    ".htpasswd", "*.htpasswd", "*passwd*", "*secret*", "*.vault",
]
DENY_DIR_NAMES = ["private"]
PRIVATE_KEY_MARKER = b"PRIVATE KEY-----"

EVH_STAGES = ("client_request", "client_response", "upstream_request", "upstream_response")
GLOBAL_LOGS = ("sowa-config.log", "sowa-nginx.log", "sowa-mds.log")
SOWA_NON_PROFILE_DIRS = ("profile_storage", "backup", "distrib", "lost+found")

SECRET_KEY_RE = re.compile(
    r"(?i)(\b[\w.-]*(?:password|passwd|pwd|secret|token|api[_-]?key|private[_-]?key|"
    r"passphrase|pass_phrase|credentials?|client_secret|ssl_password_file)[\w.-]*\b"
    r"[\"']?\s*[:=]\s*)(\"[^\"]*\"|'[^']*'|[^\s,;}#]+)"
)
AUTH_HEADER_RE = re.compile(r"(?i)(\b(?:proxy-)?authorization[\"']?\s*[:=]\s*[\"']?)(\w+\s+)?([^\s\"',;]+)")
PRIVATE_KEY_BLOCK_RE = re.compile(
    r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?-----END [A-Z ]*PRIVATE KEY-----", re.S
)

NGINX_ERROR_RE = re.compile(
    r"^(\d{4}/\d{2}/\d{2} \d{2}:\d{2}:\d{2}) \[(\w+)\] (\d+)#(\d+): (?:\*(\d+) )?(.*)$"
)
ACCESS_REQUEST_RE = re.compile(
    r"\"(GET|POST|PUT|DELETE|PATCH|HEAD|OPTIONS|CONNECT|TRACE) (\S+)(?: HTTP/[\d.]+)?\" (\d{3}) "
)
ACCESS_STATUS_FALLBACK_RE = re.compile(r"(?:^|[\s\"=])([1-5]\d\d)(?=[\s\"]|$)")
MODSEC_RE = re.compile(r"ModSecurity: (.*?)(?: Matched| \[|$)")
MODSEC_TAG_RE = re.compile(r"\[(id|msg|uri|unique_id|severity|file|line) \"([^\"]*)\"\]")

LOG_LEVELS = ["debug", "info", "notice", "warn", "error", "crit", "alert", "emerg"]


# --------------------------------------------------------------------------
# Configuration
# --------------------------------------------------------------------------

class Config(object):
    def __init__(self, args):
        self.sowa_root = os.path.abspath(args.sowa_root)
        self.logs_root = os.path.abspath(args.logs_root)
        self.run_root = os.path.abspath(args.run_root)
        self.install_root = os.path.abspath(args.install_root)
        self.profile_storage = os.path.join(self.sowa_root, "profile_storage")
        self.extra_roots = [os.path.abspath(p) for p in (args.extra_root or [])]
        roots = [self.sowa_root, self.logs_root, self.run_root, self.install_root]
        roots += self.extra_roots
        self.roots = []
        for r in roots:
            real = os.path.realpath(r)
            if real not in self.roots:
                self.roots.append(real)
        self.redact = not args.no_redact
        self.allow_status = not args.no_status
        self.max_output_chars = args.max_output_chars
        self.max_scan_bytes = args.max_scan_mb * 1024 * 1024
        self.deny_globs = list(DENY_NAME_GLOBS) + list(args.deny or [])


CONFIG = None


# --------------------------------------------------------------------------
# Errors
# --------------------------------------------------------------------------

class ToolError(Exception):
    """Reported to the client as a tool result with isError=true."""


class RpcError(Exception):
    def __init__(self, code, message, data=None, http_status=200):
        Exception.__init__(self, message)
        self.code = code
        self.message = message
        self.data = data
        self.http_status = http_status

    def to_json(self):
        err = {"code": self.code, "message": self.message}
        if self.data is not None:
            err["data"] = self.data
        return err


# --------------------------------------------------------------------------
# Filesystem access control
# --------------------------------------------------------------------------

def _under(path, root):
    return path == root or path.startswith(root.rstrip(os.sep) + os.sep)


def is_denied_name(path):
    name = os.path.basename(path).lower()
    for g in CONFIG.deny_globs:
        if fnmatch.fnmatch(name, g.lower()):
            return True
    parts = path.split(os.sep)
    for i, part in enumerate(parts[:-1]):
        if part in DENY_DIR_NAMES and i > 0 and parts[i - 1] == "cert":
            return True
    return False


def contains_private_key(data):
    return PRIVATE_KEY_MARKER in data and b"-----BEGIN " in data


def file_has_private_key(real, limit=8 * 1024 * 1024):
    """Scan the head of a file (decompressed for .gz) for a PEM private key."""
    try:
        with open_maybe_gzip(real) as f:
            prev = b""
            read = 0
            while read < limit:
                chunk = f.read(1024 * 1024)
                if not chunk:
                    break
                read += len(chunk)
                if contains_private_key(prev[-64:] + chunk):
                    return True
                prev = chunk
    except (OSError, EOFError, ValueError):
        return False
    return False


def ensure_no_private_key(real):
    if file_has_private_key(real):
        raise ToolError("access denied: %s contains a private key" % real)


def resolve_path(path, must_exist=True):
    """Resolve a user path (absolute or relative to /sowa) and enforce the allowlist.

    Symlinks are resolved first, so a link inside a root that points outside of
    every root is rejected.
    """
    if not isinstance(path, str) or not path.strip():
        raise ToolError("path is empty")
    if "\x00" in path:
        raise ToolError("path contains NUL byte")
    p = path.strip()
    if not os.path.isabs(p):
        p = os.path.join(CONFIG.sowa_root, p)
    real = os.path.realpath(p)
    if not any(_under(real, r) for r in CONFIG.roots):
        raise ToolError(
            "access denied: %s is outside allowed roots %s" % (real, ", ".join(CONFIG.roots))
        )
    if is_denied_name(real) or is_denied_name(p):
        raise ToolError("access denied: %s matches a protected file pattern" % real)
    if must_exist and not os.path.exists(real):
        raise ToolError("not found: %s" % real)
    return real


def require_regular_file(real):
    try:
        st = os.stat(real)
    except OSError as e:
        raise ToolError("cannot stat %s: %s" % (real, e))
    if not stat.S_ISREG(st.st_mode):
        raise ToolError("%s is not a regular file" % real)
    return st


def check_profile_name(name):
    if not isinstance(name, str) or not re.match(r"^[A-Za-z0-9_.@-]{1,128}$", name or ""):
        raise ToolError("invalid profile name: %r" % (name,))
    if name in (".", ".."):
        raise ToolError("invalid profile name: %r" % (name,))
    return name


def fmt_time(ts):
    lt = time.localtime(ts)
    off = -time.altzone if (time.daylight and lt.tm_isdst > 0) else -time.timezone
    sign = "+" if off >= 0 else "-"
    off = abs(off)
    return time.strftime("%Y-%m-%d %H:%M:%S", lt) + " %s%02d:%02d" % (sign, off // 3600, (off % 3600) // 60)


def fmt_size(n):
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return ("%d %s" % (n, unit)) if unit == "B" else ("%.1f %s" % (n, unit))
        n /= 1024.0
    return str(n)


def file_kind(mode):
    if stat.S_ISDIR(mode):
        return "dir"
    if stat.S_ISREG(mode):
        return "file"
    if stat.S_ISLNK(mode):
        return "link"
    if stat.S_ISSOCK(mode):
        return "socket"
    if stat.S_ISFIFO(mode):
        return "fifo"
    return "other"


def entry_info(path):
    try:
        lst = os.lstat(path)
    except OSError as e:
        return {"path": path, "error": str(e)}
    info = {
        "name": os.path.basename(path),
        "path": path,
        "type": file_kind(lst.st_mode),
        "size": lst.st_size,
        "mtime": fmt_time(lst.st_mtime),
        "mode": stat.filemode(lst.st_mode),
    }
    if stat.S_ISLNK(lst.st_mode):
        try:
            info["target"] = os.readlink(path)
        except OSError:
            pass
    if is_denied_name(path):
        info["protected"] = True
    return info


# --------------------------------------------------------------------------
# Text helpers
# --------------------------------------------------------------------------

def redact(text):
    if not CONFIG.redact or not text:
        return text
    text = PRIVATE_KEY_BLOCK_RE.sub("-----PRIVATE KEY REDACTED-----", text)
    text = SECRET_KEY_RE.sub(lambda m: m.group(1) + "***", text)
    text = AUTH_HEADER_RE.sub(lambda m: m.group(1) + (m.group(2) or "") + "***", text)
    return text


def looks_binary(chunk):
    if not chunk:
        return False
    if b"\x00" in chunk:
        return True
    try:
        chunk.decode("utf-8")
        return False
    except UnicodeDecodeError as e:
        # A multibyte char cut at the end of the chunk is not a sign of binary data.
        return e.start < len(chunk) - 4


def decode(b):
    return b.decode("utf-8", "replace")


def open_maybe_gzip(real):
    if real.endswith(".gz"):
        return gzip.open(real, "rb")
    return open(real, "rb")


def compile_regex(pattern, ignore_case):
    if pattern is None or pattern == "":
        return None
    if len(pattern) > 1000:
        raise ToolError("regex is too long")
    try:
        return re.compile(pattern, re.I if ignore_case else 0)
    except re.error as e:
        raise ToolError("invalid regex: %s" % e)


def tail_lines(real, n, max_bytes):
    """Last n lines of a file; plain files are read backwards in blocks."""
    if real.endswith(".gz"):
        dq = collections.deque(maxlen=n)
        read = 0
        with gzip.open(real, "rb") as f:
            for line in f:
                read += len(line)
                dq.append(line)
                if read > max_bytes * 8:
                    break
        return [decode(x).rstrip("\r\n") for x in dq], read > max_bytes * 8
    with open(real, "rb") as f:
        f.seek(0, os.SEEK_END)
        size = f.tell()
        pos = size
        buf = b""
        block = 64 * 1024
        truncated = False
        while pos > 0 and buf.count(b"\n") <= n:
            step = min(block, pos)
            pos -= step
            f.seek(pos)
            buf = f.read(step) + buf
            if size - pos > max_bytes:
                truncated = True
                break
    lines = buf.split(b"\n")
    if lines and lines[-1] == b"":
        lines.pop()
    if pos > 0 and lines:
        lines = lines[1:]
    return [decode(x).rstrip("\r") for x in lines[-n:]], truncated


def iter_tail_lines(real, max_lines):
    if file_has_private_key(real):
        return []
    lines, _ = tail_lines(real, max_lines, CONFIG.max_scan_bytes)
    return lines


# --------------------------------------------------------------------------
# Minimal YAML subset parser (block mappings/sequences, scalars, flow lists)
# --------------------------------------------------------------------------

class YamlError(Exception):
    pass


def _strip_comment(line):
    out = []
    q = None
    prev = " "
    for ch in line:
        if q:
            out.append(ch)
            if ch == q:
                q = None
        else:
            if ch in ("'", '"') and prev in " :-[{,":
                q = ch
            elif ch == "#" and prev in " \t":
                break
            out.append(ch)
        prev = ch
    return "".join(out).rstrip()


def _split_key(content):
    q = None
    for i, ch in enumerate(content):
        if q:
            if ch == q:
                q = None
            continue
        if ch in ("'", '"') and i == 0:
            q = ch
            continue
        if ch == ":" and (i + 1 == len(content) or content[i + 1] in " \t"):
            return content[:i].strip(), content[i + 1:].strip()
    return None, None


def _split_flow(s):
    parts, depth, q, cur = [], 0, None, []
    for ch in s:
        if q:
            cur.append(ch)
            if ch == q:
                q = None
            continue
        if ch in ("'", '"'):
            q = ch
        elif ch in "[{":
            depth += 1
        elif ch in "]}":
            depth -= 1
        elif ch == "," and depth == 0:
            parts.append("".join(cur).strip())
            cur = []
            continue
        cur.append(ch)
    if "".join(cur).strip():
        parts.append("".join(cur).strip())
    return parts


def _scalar(s):
    s = s.strip()
    if s == "" or s in ("~", "null", "Null", "NULL"):
        return None
    if s[0] == '"' and s.endswith('"') and len(s) >= 2:
        try:
            return json.loads(s)
        except ValueError:
            return s[1:-1]
    if s[0] == "'" and s.endswith("'") and len(s) >= 2:
        return s[1:-1].replace("''", "'")
    if s.startswith("[") and s.endswith("]"):
        return [_scalar(x) for x in _split_flow(s[1:-1])]
    if s.startswith("{") and s.endswith("}"):
        d = {}
        for item in _split_flow(s[1:-1]):
            k, v = _split_key(item)
            if k is None:
                d[item] = None
            else:
                d[_scalar(k)] = _scalar(v)
        return d
    low = s.lower()
    if low in ("true", "yes", "on"):
        return True
    if low in ("false", "no", "off"):
        return False
    if re.match(r"^[-+]?\d+$", s) and not (len(s) > 1 and s.lstrip("+-").startswith("0")):
        return int(s)
    if re.match(r"^[-+]?\d+\.\d+$", s):
        return float(s)
    return s


class _Yaml(object):
    def __init__(self, text):
        self.lines = []
        self.raw = text.split("\n")
        for idx, raw in enumerate(self.raw):
            raw = raw.replace("\t", "    ").rstrip("\r")
            if raw.strip() in ("---", "...") and not raw.startswith(" "):
                continue
            stripped = _strip_comment(raw)
            if not stripped.strip():
                continue
            if stripped.lstrip().startswith("%"):
                continue
            indent = len(stripped) - len(stripped.lstrip(" "))
            self.lines.append([indent, stripped.strip(), idx])
        self.i = 0

    def peek(self):
        return self.lines[self.i] if self.i < len(self.lines) else None

    def parse(self):
        if not self.lines:
            return None
        v = self.block(self.lines[0][0])
        if self.i < len(self.lines):
            raise YamlError("unexpected content at line %d" % (self.lines[self.i][2] + 1))
        return v

    @staticmethod
    def is_seq(content):
        return content == "-" or content.startswith("- ")

    @staticmethod
    def is_include(content):
        return content.startswith("!include:") or content.startswith("!include :")

    def include_then_seq(self, indent):
        j = self.i
        while j < len(self.lines) and self.lines[j][0] == indent and self.is_include(self.lines[j][1]):
            j += 1
        return j > self.i and j < len(self.lines) and self.lines[j][0] == indent \
            and self.is_seq(self.lines[j][1])

    def block(self, indent):
        ln = self.peek()
        if ln is None:
            return None
        if self.is_seq(ln[1]) or self.include_then_seq(ln[0]):
            return self.seq(ln[0])
        return self.mapping(ln[0])

    def block_scalar(self, parent_indent, style):
        start = self.lines[self.i - 1][2] + 1
        out = []
        j = start
        block_indent = None
        while j < len(self.raw):
            raw = self.raw[j].replace("\t", "    ").rstrip("\r")
            if raw.strip() == "":
                out.append("")
                j += 1
                continue
            ind = len(raw) - len(raw.lstrip(" "))
            if ind <= parent_indent:
                break
            if block_indent is None:
                block_indent = ind
            out.append(raw[block_indent:])
            j += 1
        while self.i < len(self.lines) and self.lines[self.i][2] < j:
            self.i += 1
        while out and out[-1] == "":
            out.pop()
        if style.startswith(">"):
            return " ".join(x for x in out)
        return "\n".join(out)

    def value_after(self, rest, indent, seq_parent=False):
        if rest in ("|", "|-", "|+", ">", ">-", ">+"):
            return self.block_scalar(indent, rest)
        if rest.startswith("&"):
            rest = rest.split(None, 1)[1] if " " in rest else ""
        if rest == "":
            nxt = self.peek()
            if nxt is None:
                return None
            if nxt[0] > indent or (nxt[0] == indent and self.is_seq(nxt[1]) and not seq_parent):
                return self.block(nxt[0])
            if nxt[0] == indent and not seq_parent and self.is_include(nxt[1]):
                # `key:` followed by `!include: f` on the same column: sowa-config takes the
                # value of `key` from the file (plus any `- item` lines that follow).
                return self.seq(indent)
            return None
        return _scalar(rest)

    def mapping(self, indent):
        result = collections.OrderedDict()
        while True:
            ln = self.peek()
            if ln is None or ln[0] != indent or self.is_seq(ln[1]):
                if ln is not None and ln[0] > indent:
                    raise YamlError("bad indentation at line %d" % (ln[2] + 1))
                return result
            key, rest = _split_key(ln[1])
            if key is None:
                raise YamlError("expected 'key: value' at line %d" % (ln[2] + 1))
            self.i += 1
            result[_scalar(key) if key[:1] in "'\"" else key] = self.value_after(rest, indent)

    def seq(self, indent):
        result = []
        while True:
            ln = self.peek()
            if ln is not None and ln[0] == indent and self.is_include(ln[1]):
                key, rest = _split_key(ln[1])
                self.i += 1
                result.append(collections.OrderedDict([("!include", self.value_after(rest, indent))]))
                continue
            if ln is None or ln[0] != indent or not self.is_seq(ln[1]):
                if ln is not None and ln[0] > indent:
                    raise YamlError("bad indentation at line %d" % (ln[2] + 1))
                return result
            content = ln[1][1:].lstrip(" ")
            if content == "":
                self.i += 1
                result.append(self.value_after("", indent, seq_parent=True))
                continue
            key, rest = _split_key(content)
            if key is not None and not content.startswith(("'", '"', "[", "{")) or (
                key is not None and content[:1] in "'\"" and content.find(":") > content.find(content[0], 1)
            ):
                offset = len(ln[1]) - len(content)
                ln[0] = indent + offset
                ln[1] = content
                result.append(self.mapping(indent + offset))
            else:
                self.i += 1
                result.append(_scalar(content))


def parse_yaml(text):
    return _Yaml(text).parse()


# --------------------------------------------------------------------------
# SOWA domain helpers
# --------------------------------------------------------------------------

def _listdir(path):
    try:
        return sorted(os.listdir(path))
    except OSError:
        return []


def discover_profiles():
    """Map profile name -> where it was seen (storage kind, logs, run dir)."""
    profiles = collections.OrderedDict()

    def add(name, key, value):
        p = profiles.setdefault(name, {"name": name})
        p.setdefault(key, [])
        if value not in p[key]:
            p[key].append(value)

    for kind in _listdir(CONFIG.profile_storage):
        kdir = os.path.join(CONFIG.profile_storage, kind)
        if not os.path.isdir(kdir) or kind == "storage":
            continue
        for name in _listdir(kdir):
            if os.path.isdir(os.path.join(kdir, name)):
                add(name, "storage", os.path.join(kdir, name))
    for name in _listdir(CONFIG.sowa_root):
        d = os.path.join(CONFIG.sowa_root, name)
        if name in SOWA_NON_PROFILE_DIRS or not os.path.isdir(d) or os.path.islink(d):
            continue
        if any(os.path.isdir(os.path.join(d, sub)) for sub in ("system", "services")):
            add(name, "generated", d)
    for name in _listdir(CONFIG.logs_root):
        if os.path.isdir(os.path.join(CONFIG.logs_root, name)):
            add(name, "logs", os.path.join(CONFIG.logs_root, name))
    for name in _listdir(CONFIG.run_root):
        if os.path.isdir(os.path.join(CONFIG.run_root, name)):
            add(name, "run", os.path.join(CONFIG.run_root, name))
    for name, p in profiles.items():
        sock = os.path.join(CONFIG.run_root, name, "service_profile_status.sock")
        p["status_socket"] = sock if os.path.exists(sock) else None
    return profiles


def profile_dirs(profile):
    check_profile_name(profile)
    profiles = discover_profiles()
    if profile not in profiles:
        raise ToolError(
            "profile %r not found. Known profiles: %s" % (profile, ", ".join(profiles) or "none")
        )
    return profiles[profile]


def walk_files(top, max_depth=8, max_files=20000):
    top_depth = top.rstrip(os.sep).count(os.sep)
    count = 0
    for dirpath, dirnames, filenames in os.walk(top, followlinks=False):
        if dirpath.count(os.sep) - top_depth >= max_depth:
            dirnames[:] = []
        dirnames.sort()
        for fn in sorted(filenames):
            count += 1
            if count > max_files:
                return
            yield os.path.join(dirpath, fn)


def find_profile_configs(profile):
    """YAML files that describe the profile, best candidates first."""
    info = profile_dirs(profile)
    candidates = []
    search_dirs = list(info.get("storage", []))
    for d in info.get("generated", []):
        search_dirs.append(os.path.join(d, "system"))
    search_dirs.append(os.path.join(CONFIG.sowa_root, "backup", profile, "restored"))
    for d in search_dirs:
        if not os.path.isdir(d):
            continue
        for path in walk_files(d, max_depth=3, max_files=5000):
            if path.lower().endswith((".yml", ".yaml")) and "/schemes/" not in path:
                candidates.append(path)
    for root in CONFIG.extra_roots:
        if not os.path.isdir(root):
            continue
        for path in walk_files(root, max_depth=4, max_files=5000):
            if not path.lower().endswith((".yml", ".yaml")):
                continue
            base = os.path.splitext(os.path.basename(path))[0]
            if base == profile:
                candidates.append(path)
                continue
            try:
                with open(path, "rb") as f:
                    head = decode(f.read(4096))
                if re.search(r"(?m)^profile:\s*[\"']?%s[\"']?\s*$" % re.escape(profile), head):
                    candidates.append(path)
            except OSError:
                pass

    def score(path):
        base = os.path.splitext(os.path.basename(path))[0]
        s = 0
        if base == profile:
            s -= 10
        if base in ("config", "profile", "main"):
            s -= 3
        try:
            with open(path, "rb") as f:
                head = decode(f.read(4096))
            if re.search(r"(?m)^service:", head):
                s -= 5
            if re.search(r"(?m)^profile:", head):
                s -= 2
        except OSError:
            s += 100
        return (s, path.count(os.sep), path)

    seen = []
    for c in candidates:
        if c not in seen and not is_denied_name(c):
            seen.append(c)
    return sorted(seen, key=score)


def is_transaction_path(path):
    """EVH stage files and ModSecurity Concurrent audit files: one file per request."""
    parts = path.split(os.sep)
    for part in parts[:-1]:
        if part in EVH_STAGES or part.endswith("_mds"):
            return True
    return False


def walk_log_dir(top, max_depth=6):
    """Like walk_files, but does not descend into per-request transaction directories."""
    top_depth = top.rstrip(os.sep).count(os.sep)
    for dirpath, dirnames, filenames in os.walk(top, followlinks=False):
        if dirpath.count(os.sep) - top_depth >= max_depth:
            dirnames[:] = []
        dirnames[:] = sorted(d for d in dirnames if d not in EVH_STAGES and not d.endswith("_mds"))
        for fn in sorted(filenames):
            yield os.path.join(dirpath, fn)


def profile_log_files(profile, include_rotated=True):
    info = profile_dirs(profile)
    files = []
    for d in info.get("logs", []):
        for path in walk_log_dir(d):
            name = os.path.basename(path)
            if ".log" not in name and not name.endswith((".gz", ".debug", ".txt", ".out", ".err")):
                continue
            if not include_rotated and not name.endswith((".log", ".debug")):
                continue
            files.append(path)
    return files


def classify_log(path):
    name = os.path.basename(path).lower()
    if re.search(r"_mds\.(log|debug)", name):
        return "mds"
    if "access" in name or "acces." in name:
        return "access"
    if "error" in name:
        return "error"
    if "audit" in name:
        return "audit"
    return "other"


def collect_log_targets(args, kinds=None, include_rotated=False):
    path = args.get("path")
    profile = args.get("profile")
    file_glob = args.get("file_glob")
    if not path and not profile:
        raise ToolError("either 'profile' or 'path' is required")
    files = []
    if path:
        real = resolve_path(path)
        if os.path.isdir(real):
            for f in walk_log_dir(real, max_depth=8):
                files.append(f)
        else:
            files.append(real)
    else:
        files = profile_log_files(profile, include_rotated=True)
    out = []
    for f in files:
        name = os.path.basename(f)
        if is_denied_name(f):
            continue
        if file_glob and not fnmatch.fnmatch(name, file_glob):
            continue
        if not file_glob and not path:
            if not include_rotated and not name.endswith((".log", ".debug")):
                continue
        if kinds and classify_log(f) not in kinds and not path:
            continue
        try:
            if not stat.S_ISREG(os.stat(f).st_mode):
                continue
        except OSError:
            continue
        out.append(f)
    out.sort(key=lambda p: (-os.stat(p).st_mtime, p))
    return out


INCLUDE_KEYS = ("!include", "!include:")


def _load_included(ref, base_dir, depth, included, problems):
    if not isinstance(ref, str) or not ref.strip():
        problems.append("!include with empty or non-string value: %r" % (ref,))
        return None
    path = ref if os.path.isabs(ref) else os.path.join(base_dir, ref)
    try:
        real = resolve_path(path)
        require_regular_file(real)
    except ToolError as e:
        problems.append("!include %s: %s" % (ref, e))
        return None
    if real not in included:
        included.append(real)
    try:
        with open(real, "rb") as f:
            data = f.read(4 * 1024 * 1024)
        if contains_private_key(data):
            problems.append("!include %s: contains a private key, skipped" % ref)
            return None
        doc = parse_yaml(decode(data))
    except (OSError, YamlError) as e:
        problems.append("!include %s: %s" % (ref, e))
        return None
    return _resolve_includes(doc, os.path.dirname(real), depth + 1, included, problems)


def _resolve_includes(node, base_dir, depth, included, problems):
    """Inline `!include: file` (or a list of files) the way sowa-config does."""
    if depth > 10:
        problems.append("!include nesting deeper than 10 levels in %s" % base_dir)
        return node
    if isinstance(node, dict):
        out = collections.OrderedDict()
        for k, v in node.items():
            if k in INCLUDE_KEYS:
                refs = v if isinstance(v, list) else [v]
                for ref in refs:
                    sub = _load_included(ref, base_dir, depth, included, problems)
                    if sub is None:
                        continue
                    if not isinstance(sub, dict):
                        problems.append("!include %s inside a mapping is not a mapping" % ref)
                        continue
                    for sk, sv in sub.items():
                        if sk in out and isinstance(out[sk], list) and isinstance(sv, list):
                            out[sk] = out[sk] + sv
                        else:
                            out[sk] = sv
            else:
                out[k] = _resolve_includes(v, base_dir, depth, included, problems)
        return out
    if isinstance(node, list):
        out = []
        for item in node:
            if isinstance(item, dict) and len(item) == 1 and list(item.keys())[0] in INCLUDE_KEYS:
                ref = list(item.values())[0]
                for r in (ref if isinstance(ref, list) else [ref]):
                    sub = _load_included(r, base_dir, depth, included, problems)
                    if isinstance(sub, list):
                        out.extend(sub)
                    elif sub is not None:
                        out.append(sub)
            else:
                out.append(_resolve_includes(item, base_dir, depth, included, problems))
        return out
    return node


def load_profile_yaml(path):
    """Parse a profile YAML with !include resolved. Returns (doc, included_files, problems)."""
    with open(path, "rb") as f:
        data = f.read(4 * 1024 * 1024)
    if contains_private_key(data):
        raise ToolError("%s contains a private key" % path)
    doc = parse_yaml(decode(data))
    included, problems = [], []
    doc = _resolve_includes(doc, os.path.dirname(path), 0, included, problems)
    return doc, included, problems


def walk_values(node, path=""):
    if isinstance(node, dict):
        for k, v in node.items():
            p = "%s.%s" % (path, k) if path else str(k)
            yield p, k, v
            for item in walk_values(v, p):
                yield item
    elif isinstance(node, list):
        for i, v in enumerate(node):
            p = "%s[%d]" % (path, i)
            yield p, None, v
            for item in walk_values(v, p):
                yield item


def summarize_profile(doc, config_path):
    """Short, debug oriented summary of a parsed SOWA profile YAML."""
    summary = collections.OrderedDict()
    problems = []
    if not isinstance(doc, dict):
        return {"note": "top level is not a mapping"}, ["top level YAML is not a mapping"]
    for k in ("profile", "version", "profile_version"):
        if k in doc:
            summary[k] = doc.get(k)
    system = doc.get("system")
    if isinstance(system, dict):
        sysinfo = collections.OrderedDict()
        for k, v in system.items():
            if not isinstance(v, (dict, list)):
                sysinfo[k] = v
        opt = system.get("optional")
        if isinstance(opt, dict):
            for k, v in opt.items():
                if not isinstance(v, (dict, list)):
                    sysinfo["optional." + str(k)] = v
        summary["system"] = sysinfo
    services = doc.get("service")
    svc_out = collections.OrderedDict()
    listen_ports = collections.defaultdict(list)
    if isinstance(services, dict):
        for stype, items in services.items():
            if isinstance(items, dict):
                items = [items]
            if not isinstance(items, list):
                continue
            lst = []
            for item in items:
                if not isinstance(item, dict):
                    continue
                s = collections.OrderedDict()
                for k in ("id", "name", "url", "hostname", "upstream_group_id", "type"):
                    if k in item:
                        s[k] = item[k]
                ports = []
                for l in item.get("listen") or []:
                    if isinstance(l, dict):
                        ports.append(l.get("port") if "port" in l else l)
                    else:
                        ports.append(l)
                if ports:
                    s["listen"] = ports
                    for p in ports:
                        listen_ports[str(p)].append("%s/%s" % (stype, item.get("id")))
                aq = item.get("allowed_queries")
                if isinstance(aq, list):
                    s["allowed_methods"] = [
                        (q.get("method") if isinstance(q, dict) else q) for q in aq
                    ]
                groups = item.get("upstream_groups")
                group_ids = []
                if isinstance(groups, list):
                    gl = []
                    for g in groups:
                        if not isinstance(g, dict):
                            continue
                        group_ids.append(g.get("id"))
                        servers = []
                        for srv in g.get("servers") or []:
                            servers.append(srv.get("server") if isinstance(srv, dict) else srv)
                        gl.append({"id": g.get("id"), "servers": servers})
                    s["upstream_groups"] = gl
                ug = item.get("upstream_group_id")
                if ug is not None and group_ids and ug not in group_ids:
                    problems.append(
                        "%s/%s: upstream_group_id %r is not declared in upstream_groups %r"
                        % (stype, item.get("id"), ug, group_ids)
                    )
                validators = item.get("validators")
                if isinstance(validators, dict):
                    vs = collections.OrderedDict()
                    for vtype, vdef in validators.items():
                        rules = []
                        if isinstance(vdef, dict):
                            for direction in ("request", "response"):
                                for r in vdef.get(direction) or []:
                                    if isinstance(r, dict):
                                        rules.append(
                                            "%s %s -> %s"
                                            % (direction, r.get("method", "*"), r.get("schema"))
                                        )
                        vs[vtype] = rules
                    s["validators"] = vs
                other = [k for k in item.keys() if k not in s and k not in (
                    "listen", "allowed_queries", "upstream_groups", "validators")]
                if other:
                    s["other_keys"] = other
                lst.append(s)
            svc_out[stype] = lst
    summary["services"] = svc_out
    for port, users in listen_ports.items():
        if len(users) > 1:
            problems.append("port %s is listened by several services: %s" % (port, ", ".join(users)))

    base_dirs = [os.path.dirname(config_path)]
    prof = doc.get("profile")
    if isinstance(prof, str) and re.match(r"^[A-Za-z0-9_.@-]+$", prof):
        for kind in _listdir(CONFIG.profile_storage):
            d = os.path.join(CONFIG.profile_storage, kind, prof)
            if os.path.isdir(d) and d not in base_dirs:
                base_dirs.append(d)
    refs = []
    for p, key, value in walk_values(doc):
        if key in ("schema", "request_schema", "response_schema", "file", "path", "cert",
                   "certificate", "ssl_certificate", "ca", "crl", "script") and isinstance(value, str):
            refs.append((p, value))
    checked = []
    for p, value in refs:
        if "://" in value or "$" in value or ".vault." in "." + p:
            continue
        # `path`/`file` are also used for Vault secret paths and in-profile keys like `oauth`.
        if p.rsplit(".", 1)[-1] in ("path", "file") and not re.search(r"\.[A-Za-z0-9]{1,8}$", value):
            continue
        if os.path.isabs(value):
            candidates = [value]
        else:
            candidates = [os.path.join(b, value) for b in base_dirs]
        found = next((c for c in candidates if os.path.exists(c)), None)
        checked.append({"key": p, "value": value, "found": found})
        if not found:
            problems.append("%s: referenced file %r not found (looked in %s)" % (
                p, value, ", ".join(candidates)))
    if checked:
        summary["referenced_files"] = checked
    return summary, problems


def http_get_status(profile=None, port=None, path="/status", timeout=5.0):
    if path is None:
        path = "/status"
    if not re.match(r"^/[A-Za-z0-9_./?=&%-]*$", path) or ".." in path:
        raise ToolError("invalid status path")
    req = (
        "GET %s HTTP/1.0\r\nHost: localhost\r\nUser-Agent: %s/%s\r\n"
        "Accept: application/json\r\nConnection: close\r\n\r\n" % (path, SERVER_NAME, SERVER_VERSION)
    ).encode("ascii")
    if port is not None:
        target = "http://127.0.0.1:%d%s" % (port, path)
        sock = socket.create_connection(("127.0.0.1", port), timeout=timeout)
    else:
        check_profile_name(profile)
        sock_path = os.path.join(CONFIG.run_root, profile, "service_profile_status.sock")
        real = resolve_path(sock_path)
        if not stat.S_ISSOCK(os.stat(real).st_mode):
            raise ToolError("%s is not a unix socket" % real)
        target = "unix:%s %s" % (real, path)
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.settimeout(timeout)
        sock.connect(real)
    try:
        sock.sendall(req)
        chunks = []
        total = 0
        while True:
            data = sock.recv(65536)
            if not data:
                break
            chunks.append(data)
            total += len(data)
            if total > 16 * 1024 * 1024:
                break
    finally:
        sock.close()
    raw = b"".join(chunks)
    head, _, body = raw.partition(b"\r\n\r\n")
    head_lines = decode(head).split("\r\n")
    status_line = head_lines[0] if head_lines else ""
    headers = {}
    for h in head_lines[1:]:
        k, _, v = h.partition(":")
        headers[k.strip().lower()] = v.strip()
    if headers.get("transfer-encoding", "").lower() == "chunked":
        body = _dechunk(body)
    return target, status_line, headers, body


def _dechunk(body):
    out = io.BytesIO()
    rest = body
    while rest:
        line, _, rest = rest.partition(b"\r\n")
        try:
            n = int(line.split(b";")[0].strip() or b"0", 16)
        except ValueError:
            break
        if n == 0:
            break
        out.write(rest[:n])
        rest = rest[n + 2:]
    return out.getvalue()


# --------------------------------------------------------------------------
# Tool implementations
# --------------------------------------------------------------------------

def find_registry_files():
    """profiles.yml of the configurator (profile registry with configured flag and pid)."""
    found = []
    for root in (os.path.join(CONFIG.install_root, "sowa-config"), CONFIG.profile_storage):
        if not os.path.isdir(root):
            continue
        for path in walk_files(root, max_depth=4, max_files=5000):
            if os.path.basename(path) == "profiles.yml":
                found.append(path)
    return found[:5]


def tool_sowa_overview(args):
    lines = ["SOWA read-only debug server %s" % SERVER_VERSION, ""]
    lines.append("Allowed roots:")
    for r in CONFIG.roots:
        lines.append("  %s %s" % (r, "(exists)" if os.path.isdir(r) else "(missing)"))
    lines.append("")
    for label, path in (("profile storage", CONFIG.profile_storage), ("logs", CONFIG.logs_root),
                        ("runtime", CONFIG.run_root), ("install", CONFIG.install_root)):
        lines.append("%-16s %s %s" % (label + ":", path, "" if os.path.isdir(path) else "(missing)"))
    kinds = [k for k in _listdir(CONFIG.profile_storage)
             if os.path.isdir(os.path.join(CONFIG.profile_storage, k))]
    if kinds:
        lines.append("storage kinds:   %s" % ", ".join(kinds))
    lines.append("")
    lines.append("Global logs:")
    for name in GLOBAL_LOGS:
        p = os.path.join(CONFIG.logs_root, name)
        try:
            st = os.stat(p)
            lines.append("  %-40s %10s  %s" % (p, fmt_size(st.st_size), fmt_time(st.st_mtime)))
        except OSError:
            lines.append("  %-40s (missing)" % p)
    lines.append("")
    profiles = discover_profiles()
    lines.append("Profiles (%d):" % len(profiles))
    for name, p in profiles.items():
        flags = []
        if p.get("generated"):
            flags.append("configured")
        if p.get("storage"):
            flags.append("resources")
        if p.get("logs"):
            flags.append("logs")
        if p.get("run"):
            flags.append("run")
        if p.get("status_socket"):
            flags.append("status.sock")
        pids = [f for f in _listdir(os.path.join(CONFIG.run_root, name)) if f.endswith(".pid")]
        if pids:
            flags.append("pid: %s" % ", ".join(pids[:5]))
        lines.append("  %-32s %s" % (name, ", ".join(flags)))
    special = [os.path.join(CONFIG.profile_storage, "storage", "settings.yml")]
    special += find_registry_files()
    for sp in special:
        if not os.path.isfile(sp) or is_denied_name(sp):
            continue
        try:
            with open(sp, "rb") as f:
                data = f.read(64 * 1024)
        except OSError:
            continue
        if contains_private_key(data):
            continue
        lines.append("")
        lines.append("%s:" % sp)
        lines.extend("  " + l for l in redact(decode(data)).rstrip().splitlines()[:200])
    version_files = []
    for root in (CONFIG.install_root, CONFIG.sowa_root):
        for path in walk_files(root, max_depth=3, max_files=3000) if os.path.isdir(root) else []:
            name = os.path.basename(path).lower()
            if name in ("version", "version.txt", "build.info", "release", "manifest.mf") or \
                    name.endswith(".version"):
                version_files.append(path)
    if version_files:
        lines.append("")
        lines.append("Version files:")
        for vf in version_files[:20]:
            try:
                with open(vf, "rb") as f:
                    content = decode(f.read(300)).strip().replace("\n", " | ")
            except OSError as e:
                content = str(e)
            lines.append("  %s: %s" % (vf, content))
    lines.append("")
    lines.append("Server options: redact=%s, status_interface=%s, max_scan=%s"
                 % (CONFIG.redact, CONFIG.allow_status, fmt_size(CONFIG.max_scan_bytes)))
    return "\n".join(lines)


def tool_list_profiles(args):
    profiles = discover_profiles()
    if not profiles:
        return "No profiles found under %s, %s, %s" % (
            CONFIG.profile_storage, CONFIG.logs_root, CONFIG.run_root)
    return json.dumps(list(profiles.values()), ensure_ascii=False, indent=2)


def tool_profile_info(args):
    profile = check_profile_name(args["profile"])
    info = profile_dirs(profile)
    out = collections.OrderedDict()
    out["profile"] = profile
    out["generated_dirs"] = info.get("generated", [])
    out["storage_dirs"] = info.get("storage", [])
    out["log_dirs"] = info.get("logs", [])
    out["run_dirs"] = info.get("run", [])
    out["status_socket"] = info.get("status_socket")
    for d in info.get("run", []):
        pids = collections.OrderedDict()
        for fn in _listdir(d):
            if fn.endswith(".pid"):
                try:
                    with open(os.path.join(d, fn), "rb") as f:
                        pid = decode(f.read(32)).strip()
                    alive = pid.isdigit() and os.path.exists("/proc/%s" % pid)
                    pids[fn] = "%s (%s)" % (pid, "running" if alive else "not running")
                except OSError as e:
                    pids[fn] = str(e)
        if pids:
            out["pid_files"] = pids
    configs = find_profile_configs(profile)
    out["config_files"] = configs
    for d in info.get("generated", []):
        gen = collections.OrderedDict()
        for sub in ("system", "services"):
            sd = os.path.join(d, sub)
            if os.path.isdir(sd):
                gen[sub] = [os.path.relpath(p, sd) for p in walk_files(sd, max_depth=3, max_files=500)][:200]
        out["generated_files"] = gen
    resources = []
    for d in info.get("storage", []):
        for path in walk_files(d, max_depth=5, max_files=2000):
            resources.append(os.path.relpath(path, d))
    out["storage_files"] = resources[:300]
    if len(resources) > 300:
        out["storage_files_truncated"] = len(resources)
    evh = collections.OrderedDict()
    for d in info.get("logs", []):
        for dirpath, dirnames, _ in os.walk(d):
            for stage in EVH_STAGES:
                if stage in dirnames:
                    sd = os.path.join(dirpath, stage)
                    evh[os.path.relpath(sd, d)] = len(_listdir(sd))
            dirnames[:] = [x for x in dirnames if x not in EVH_STAGES and not x.endswith("_mds")]
    if evh:
        out["evh_transaction_dirs"] = evh
    logs = []
    for f in profile_log_files(profile):
        try:
            st = os.stat(f)
            logs.append({"path": f, "kind": classify_log(f), "size": fmt_size(st.st_size),
                         "mtime": fmt_time(st.st_mtime)})
        except OSError:
            pass
    logs.sort(key=lambda x: x["path"])
    out["log_files"] = logs[:200]
    if configs:
        main = configs[0]
        out["main_config"] = main
        try:
            doc, included, inc_problems = load_profile_yaml(main)
            summary, problems = summarize_profile(doc, main)
            if included:
                out["included_files"] = included
            out["summary"] = summary
            out["problems"] = inc_problems + problems
        except YamlError as e:
            out["summary_error"] = "YAML subset parser failed: %s (use get_profile_config for raw text)" % e
        except Exception as e:  # noqa
            out["summary_error"] = "cannot summarize: %s" % e
    else:
        out["note"] = ("No YAML config found. sowa-config takes the source YAML from any directory "
                       "(--config path/profile.yml); add that directory with --extra-root, for "
                       "example the 'proxies' directory of sowacfg.")
    return redact(json.dumps(out, ensure_ascii=False, indent=2, default=str))


def tool_get_profile_config(args):
    profile = check_profile_name(args["profile"])
    file_arg = args.get("file")
    configs = find_profile_configs(profile)
    if file_arg:
        real = resolve_path(file_arg if os.path.isabs(file_arg) else
                            os.path.join((profile_dirs(profile).get("storage") or [CONFIG.sowa_root])[0], file_arg))
    else:
        if not configs:
            raise ToolError("no YAML config found for profile %r" % profile)
        real = configs[0]
    require_regular_file(real)
    with open(real, "rb") as f:
        data = f.read(4 * 1024 * 1024)
    if looks_binary(data[:8192]):
        raise ToolError("%s looks like a binary file" % real)
    ensure_no_private_key(real)
    text = redact(decode(data))
    header = "# file: %s\n" % real
    if len(configs) > 1 and not file_arg:
        header += "# other candidates: %s\n" % ", ".join(configs[1:10])
    if args.get("as_json"):
        try:
            doc, included, problems = load_profile_yaml(real)
            if included:
                header += "# included: %s\n" % ", ".join(included)
            for p in problems:
                header += "# problem: %s\n" % p
            return header + redact(json.dumps(doc, ensure_ascii=False, indent=2, default=str))
        except YamlError as e:
            header += "# YAML subset parser failed: %s; raw text follows\n" % e
    return header + text


def tool_list_directory(args):
    real = resolve_path(args.get("path") or CONFIG.sowa_root)
    if not os.path.isdir(real):
        raise ToolError("%s is not a directory" % real)
    depth = int(args.get("depth", 1))
    pattern = args.get("pattern")
    max_entries = int(args.get("max_entries", 500))
    entries = []
    base_depth = real.rstrip(os.sep).count(os.sep)
    truncated = False
    for dirpath, dirnames, filenames in os.walk(real, followlinks=False):
        rel_depth = dirpath.rstrip(os.sep).count(os.sep) - base_depth
        dirnames.sort()
        names = dirnames + filenames
        if rel_depth + 1 >= depth:
            dirnames[:] = []
        for n in sorted(names):
            if pattern and not fnmatch.fnmatch(n, pattern):
                if not os.path.isdir(os.path.join(dirpath, n)):
                    continue
            entries.append(entry_info(os.path.join(dirpath, n)))
            if len(entries) >= max_entries:
                truncated = True
                break
        if truncated:
            break
    lines = ["%s (depth=%d)" % (real, depth)]
    for e in entries:
        if "error" in e:
            lines.append("  ?  %s  %s" % (e["path"], e["error"]))
            continue
        rel = os.path.relpath(e["path"], real)
        extra = (" -> " + e["target"]) if "target" in e else ""
        prot = "  [protected]" if e.get("protected") else ""
        lines.append("  %s %-6s %10s  %s  %s%s%s" % (
            e["mode"], e["type"], fmt_size(e["size"]), e["mtime"], rel + ("/" if e["type"] == "dir" else ""),
            extra, prot))
    if truncated:
        lines.append("  ... truncated at %d entries" % max_entries)
    return "\n".join(lines)


def tool_read_file(args):
    real = resolve_path(args["path"])
    st = require_regular_file(real)
    offset = max(1, int(args.get("offset", 1)))
    limit = int(args.get("limit", 500))
    max_bytes = int(args.get("max_bytes", 1024 * 1024))
    with open_maybe_gzip(real) as f:
        head = f.read(8192)
    if looks_binary(head):
        raise ToolError("%s looks like a binary file (%s)" % (real, fmt_size(st.st_size)))
    ensure_no_private_key(real)
    lines = []
    read_bytes = 0
    lineno = 0
    more = False
    with open_maybe_gzip(real) as f:
        for raw in f:
            lineno += 1
            if lineno < offset:
                read_bytes += len(raw)
                if read_bytes > CONFIG.max_scan_bytes:
                    raise ToolError("offset is too far, use tail_file instead")
                continue
            if len(lines) >= limit or read_bytes > max_bytes + CONFIG.max_scan_bytes:
                more = True
                break
            read_bytes += len(raw)
            lines.append("%6d| %s" % (lineno, decode(raw).rstrip("\r\n")))
    text = redact("\n".join(lines))
    header = "# %s  size=%s  mtime=%s  lines %d-%d%s\n" % (
        real, fmt_size(st.st_size), fmt_time(st.st_mtime), offset, offset + len(lines) - 1,
        "  (more lines follow)" if more else "")
    return header + text


def tool_tail_file(args):
    real = resolve_path(args["path"])
    st = require_regular_file(real)
    n = int(args.get("lines", 200))
    rx = compile_regex(args.get("grep"), args.get("ignore_case", True))
    with open_maybe_gzip(real) as f:
        if looks_binary(f.read(8192)):
            raise ToolError("%s looks like a binary file" % real)
    ensure_no_private_key(real)
    if rx:
        lines, truncated = tail_lines(real, 200000, CONFIG.max_scan_bytes)
        lines = [l for l in lines if rx.search(l)][-n:]
    else:
        lines, truncated = tail_lines(real, n, CONFIG.max_scan_bytes)
    header = "# %s  size=%s  mtime=%s  last %d line(s)%s%s\n" % (
        real, fmt_size(st.st_size), fmt_time(st.st_mtime), len(lines),
        (" matching %r" % args.get("grep")) if rx else "",
        "  (scan limited to last %s)" % fmt_size(CONFIG.max_scan_bytes) if truncated else "")
    return header + redact("\n".join(lines))


def tool_search_logs(args):
    rx = compile_regex(args["pattern"], args.get("ignore_case", True))
    max_matches = int(args.get("max_matches", 200))
    context = int(args.get("context", 0))
    files = collect_log_targets(args, include_rotated=bool(args.get("include_rotated", False)))
    if not files:
        raise ToolError("no log files to search")
    results = []
    scanned = 0
    total = 0
    limited = False
    for path in files:
        if total >= max_matches or scanned > CONFIG.max_scan_bytes:
            limited = True
            break
        try:
            with open_maybe_gzip(path) as f:
                if looks_binary(f.read(4096)):
                    continue
            if file_has_private_key(path):
                results.append("== %s: skipped, contains a private key" % path)
                continue
            before = collections.deque(maxlen=context)
            after_left = 0
            file_hits = []
            with open_maybe_gzip(path) as f:
                for lineno, raw in enumerate(f, 1):
                    scanned += len(raw)
                    line = decode(raw).rstrip("\r\n")
                    if rx.search(line):
                        for b in before:
                            file_hits.append(b)
                        before.clear()
                        file_hits.append("%d: %s" % (lineno, line))
                        total += 1
                        after_left = context
                        if total >= max_matches:
                            break
                    elif after_left > 0:
                        file_hits.append("%d- %s" % (lineno, line))
                        after_left -= 1
                    elif context:
                        before.append("%d- %s" % (lineno, line))
                    if scanned > CONFIG.max_scan_bytes:
                        limited = True
                        break
            if file_hits:
                results.append("== %s" % path)
                results.extend(file_hits)
        except (OSError, EOFError, ValueError) as e:
            results.append("== %s: %s" % (path, e))
    header = "# %d match(es) in %d file(s), scanned %s%s\n" % (
        total, len(files), fmt_size(scanned),
        " (limit reached, narrow the search)" if limited else "")
    return header + redact("\n".join(results))


def modsecurity_key(msg):
    """'ModSecurity: Access denied with code 403 (phase 2) rule 3553: COMODO WAF: ...' or None."""
    if "ModSecurity:" not in msg:
        return None
    m = MODSEC_RE.search(msg)
    action = re.sub(r"\d{4,}", "N", m.group(1).strip()) if m else ""
    tags = dict(MODSEC_TAG_RE.findall(msg))
    key = "ModSecurity: %s" % action
    if tags.get("id"):
        key += " rule %s" % tags["id"]
    if tags.get("msg"):
        key += ": %s" % tags["msg"]
    return key[:300]


def _normalize_message(msg):
    ms = modsecurity_key(msg)
    if ms:
        return ms
    msg = re.sub(r", (client|server|request|upstream|host|referrer): .*$", "", msg)
    msg = re.sub(r"\b\d{1,3}(?:\.\d{1,3}){3}(?::\d+)?\b", "<ip>", msg)
    msg = re.sub(r"\b[0-9a-fA-F]{16,}\b", "<hex>", msg)
    msg = re.sub(r"\d+", "N", msg)
    return msg[:240]


def tool_log_error_summary(args):
    max_lines = int(args.get("lines", 20000))
    min_level = (args.get("min_level") or "warn").lower()
    if min_level not in LOG_LEVELS:
        raise ToolError("min_level must be one of %s" % ", ".join(LOG_LEVELS))
    min_idx = LOG_LEVELS.index(min_level)
    rx = compile_regex(args.get("grep"), True)
    files = collect_log_targets(args, kinds=("error", "other", "audit"))
    if not files:
        raise ToolError("no error logs found")
    out = []
    for path in files[: int(args.get("max_files", 20))]:
        levels = collections.Counter()
        groups = collections.OrderedDict()
        unparsed = 0
        modsec = 0
        first = last = None
        for line in iter_tail_lines(path, max_lines):
            if rx and not rx.search(line):
                continue
            m = NGINX_ERROR_RE.match(line)
            if not m:
                if line.strip():
                    unparsed += 1
                continue
            ts, level, _, _, _, msg = m.groups()
            level = level.lower()
            levels[level] += 1
            is_modsec = "ModSecurity:" in msg
            if is_modsec:
                modsec += 1
            if not is_modsec and level in LOG_LEVELS and LOG_LEVELS.index(level) < min_idx:
                continue
            first = first or ts
            last = ts
            key = (level, _normalize_message(msg))
            g = groups.get(key)
            if g is None:
                groups[key] = {"count": 1, "first": ts, "last": ts, "example": line}
            else:
                g["count"] += 1
                g["last"] = ts
                g["example"] = line
        out.append("== %s" % path)
        out.append("levels: %s; ModSecurity events: %d; unparsed lines: %d; window: %s .. %s" % (
            ", ".join("%s=%d" % kv for kv in sorted(levels.items())) or "none", modsec, unparsed,
            first or "-", last or "-"))
        top = sorted(groups.items(), key=lambda kv: -kv[1]["count"])[: int(args.get("top", 15))]
        for (level, label), g in top:
            out.append("  [%s] x%d  %s .. %s  %s" % (level, g["count"], g["first"], g["last"],
                                                   label if label.startswith("ModSecurity") else ""))
            out.append("      %s" % g["example"][:1000])
        out.append("")
    return redact("\n".join(out))


def tool_access_log_stats(args):
    max_lines = int(args.get("lines", 20000))
    files = collect_log_targets(args, kinds=("access", "mds"))
    if not files:
        raise ToolError("no access logs found")
    out = []
    for path in files[: int(args.get("max_files", 20))]:
        statuses = collections.Counter()
        methods = collections.Counter()
        bad_urls = collections.Counter()
        examples = {}
        parsed = 0
        lines = iter_tail_lines(path, max_lines)
        for line in lines:
            m = ACCESS_REQUEST_RE.search(line)
            if m:
                method, url, code = m.groups()
                methods[method] += 1
            else:
                m2 = ACCESS_STATUS_FALLBACK_RE.search(line)
                if not m2:
                    continue
                method, url, code = "?", "?", m2.group(1)
            parsed += 1
            statuses[code] += 1
            if not code.startswith(("2", "3")):
                key = "%s %s %s" % (code, method, url.split("?")[0][:200])
                bad_urls[key] += 1
                examples.setdefault(code, line)
        out.append("== %s (last %d lines, parsed %d)" % (path, len(lines), parsed))
        classes = collections.Counter()
        for code, c in statuses.items():
            classes[code[0] + "xx"] += c
        out.append("classes: %s" % ", ".join("%s=%d" % kv for kv in sorted(classes.items())))
        out.append("statuses: %s" % ", ".join("%s=%d" % kv for kv in sorted(statuses.items())))
        if methods:
            out.append("methods: %s" % ", ".join("%s=%d" % kv for kv in methods.most_common()))
        if bad_urls:
            out.append("top non-2xx/3xx:")
            for k, c in bad_urls.most_common(int(args.get("top", 15))):
                out.append("  x%d  %s" % (c, k))
            out.append("examples:")
            for code in sorted(examples):
                out.append("  %s: %s" % (code, examples[code][:1000]))
        out.append("")
    return redact("\n".join(out))


def tool_profile_status(args):
    if not CONFIG.allow_status:
        raise ToolError("status interface is disabled (--no-status)")
    profile = args.get("profile")
    port = args.get("port")
    if profile is None and port is None:
        raise ToolError("either 'profile' or 'port' is required")
    try:
        target, status_line, headers, body = http_get_status(
            profile=profile, port=port, path=args.get("path", "/status"))
    except (OSError, socket.error) as e:
        raise ToolError("cannot query status interface: %s" % e)
    text = decode(body[:4 * 1024 * 1024])
    try:
        parsed = json.loads(text)
        text = json.dumps(parsed, ensure_ascii=False, indent=2)
    except ValueError:
        pass
    return "# %s\n# %s\n%s" % (target, status_line, redact(text))


def tool_find_files(args):
    root = resolve_path(args.get("root") or CONFIG.sowa_root)
    if not os.path.isdir(root):
        raise ToolError("%s is not a directory" % root)
    name_glob = args.get("name", "*")
    contains = compile_regex(args.get("contains"), True)
    max_results = int(args.get("max_results", 200))
    newer = args.get("modified_within_minutes")
    cutoff = time.time() - float(newer) * 60 if newer is not None else None
    results = []
    scanned = 0
    for path in walk_files(root, max_depth=int(args.get("max_depth", 10)), max_files=200000):
        if not fnmatch.fnmatch(os.path.basename(path), name_glob):
            continue
        try:
            st = os.lstat(path)
        except OSError:
            continue
        if cutoff is not None and st.st_mtime < cutoff:
            continue
        if contains:
            if is_denied_name(path) or not stat.S_ISREG(st.st_mode) or st.st_size > 50 * 1024 * 1024:
                continue
            if scanned > CONFIG.max_scan_bytes:
                break
            try:
                with open_maybe_gzip(path) as f:
                    data = f.read(50 * 1024 * 1024)
                scanned += len(data)
                if looks_binary(data[:4096]) or contains_private_key(data) or \
                        not contains.search(decode(data)):
                    continue
            except (OSError, EOFError, ValueError):
                continue
        results.append("%s  %10s  %s%s" % (fmt_time(st.st_mtime), fmt_size(st.st_size), path,
                                           "  [protected]" if is_denied_name(path) else ""))
        if len(results) >= max_results:
            results.append("... truncated at %d results" % max_results)
            break
    return "# %d result(s) under %s\n%s" % (len(results), root, "\n".join(results))


def tool_validate_yaml(args):
    real = resolve_path(args["path"])
    require_regular_file(real)
    try:
        doc, included, inc_problems = load_profile_yaml(real)
    except YamlError as e:
        return "YAML subset parser error: %s\n(parser supports block style used by SOWA configs; " \
               "anchors and complex keys are not supported)" % e
    summary, problems = summarize_profile(doc, real) if isinstance(doc, dict) else ({}, [])
    return redact(json.dumps({"file": real, "parsed": True, "included_files": included,
                              "problems": inc_problems + problems, "summary": summary},
                             ensure_ascii=False, indent=2, default=str))


def tool_find_request(args):
    rid = args["request_id"].strip()
    if not re.match(r"^[A-Za-z0-9._:@-]{3,128}$", rid):
        raise ToolError("request_id may contain only letters, digits and . _ : @ - (3..128 chars)")
    max_file_bytes = int(args.get("max_file_bytes", 65536))
    if args.get("profile"):
        tops = profile_dirs(args["profile"]).get("logs", [])
    else:
        tops = [os.path.join(CONFIG.logs_root, n) for n in _listdir(CONFIG.logs_root)
                if os.path.isdir(os.path.join(CONFIG.logs_root, n))]
    lifecycle = ("client_request", "upstream_request", "upstream_response", "client_response")
    stage_order = dict((s, i) for i, s in enumerate(lifecycle))
    tx_files = []
    walked = 0
    for top in tops:
        for dirpath, dirnames, filenames in os.walk(top, followlinks=False):
            dirnames.sort()
            for fn in filenames:
                walked += 1
                if rid in fn:
                    tx_files.append(os.path.join(dirpath, fn))
            if walked > 500000:
                break

    def sort_key(p):
        parent = os.path.basename(os.path.dirname(p))
        try:
            mtime = os.stat(p).st_mtime
        except OSError:
            mtime = 0
        return (os.path.dirname(os.path.dirname(p)), stage_order.get(parent, 9), mtime, p)

    out = ["# request %s: %d transaction file(s) (EVH stages, ModSecurity audit)" % (rid, len(tx_files))]
    for p in sorted(tx_files, key=sort_key)[: int(args.get("max_files", 20))]:
        if is_denied_name(p) or file_has_private_key(p):
            out.append("== %s: skipped (protected)" % p)
            continue
        try:
            st = os.stat(p)
            with open_maybe_gzip(p) as f:
                data = f.read(max_file_bytes + 1)
        except (OSError, EOFError, ValueError) as e:
            out.append("== %s: %s" % (p, e))
            continue
        parent = os.path.basename(os.path.dirname(p))
        stage = parent if parent in EVH_STAGES else ("modsecurity" if "_mds" in p else "file")
        out.append("== [%s] %s  %s  %s" % (stage, p, fmt_size(st.st_size), fmt_time(st.st_mtime)))
        if looks_binary(data[:4096]):
            out.append("(binary content)")
            continue
        text = decode(data[:max_file_bytes])
        if text.lstrip().startswith("{"):
            try:
                text = json.dumps(json.loads(text), ensure_ascii=False, indent=2)
            except ValueError:
                pass
        out.append(redact(text))
        if len(data) > max_file_bytes:
            out.append("... truncated at %d bytes" % max_file_bytes)
    if args.get("search_logs", True):
        matches = []
        scanned = 0
        rx = re.compile(re.escape(rid))
        for top in tops:
            for path in walk_log_dir(top):
                if not path.endswith((".log", ".debug")) or is_denied_name(path):
                    continue
                try:
                    with open(path, "rb") as f:
                        for lineno, raw in enumerate(f, 1):
                            scanned += len(raw)
                            if rid.encode() in raw:
                                line = decode(raw).rstrip("\r\n")
                                if rx.search(line):
                                    matches.append("%s:%d: %s" % (path, lineno, line[:2000]))
                            if len(matches) >= 100 or scanned > CONFIG.max_scan_bytes:
                                break
                except OSError:
                    continue
        out.append("")
        out.append("# %d line(s) mentioning %s in access/error/main logs (scanned %s)" % (
            len(matches), rid, fmt_size(scanned)))
        out.append(redact("\n".join(matches)))
    return "\n".join(out)


# --------------------------------------------------------------------------
# Tool registry
# --------------------------------------------------------------------------

def _obj(props, required=None):
    s = {"type": "object", "properties": props, "additionalProperties": False}
    if required:
        s["required"] = required
    return s


P_PROFILE = {"type": "string", "description": "SOWA profile name", "maxLength": 128}
P_PATH = {"type": "string", "description": "Absolute path, or relative to the SOWA root (/sowa)",
          "maxLength": 4096}

TOOLS = [
    {
        "name": "sowa_overview",
        "title": "SOWA overview",
        "description": "Overview of the SOWA host: allowed roots, profile storage, log and runtime "
                       "directories, discovered profiles and version files. Start here.",
        "inputSchema": _obj({}),
        "handler": tool_sowa_overview,
    },
    {
        "name": "list_profiles",
        "title": "List profiles",
        "description": "List SOWA profiles found in /sowa/profile_storage/*/, /sowalogs/ and /sowarun/.",
        "inputSchema": _obj({}),
        "handler": tool_list_profiles,
    },
    {
        "name": "profile_info",
        "title": "Profile details",
        "description": "Everything about one profile: generated dir /sowa/<profile>, resources in "
                       "profile_storage, config files, log files, EVH transaction dirs, pid files, "
                       "status socket, parsed config summary with !include resolved (services, ports, "
                       "upstreams, validators) and detected problems such as missing schema files.",
        "inputSchema": _obj({"profile": P_PROFILE}, ["profile"]),
        "handler": tool_profile_info,
    },
    {
        "name": "get_profile_config",
        "title": "Profile config",
        "description": "Raw YAML config of a profile (secrets are masked). Optionally a specific file "
                       "relative to the profile storage directory, or the parsed config as JSON.",
        "inputSchema": _obj({
            "profile": P_PROFILE,
            "file": {"type": "string", "maxLength": 4096,
                     "description": "File relative to profile storage dir or absolute path"},
            "as_json": {"type": "boolean", "default": False},
        }, ["profile"]),
        "handler": tool_get_profile_config,
    },
    {
        "name": "list_directory",
        "title": "List directory",
        "description": "List a directory inside the allowed roots with type, size, mtime and mode.",
        "inputSchema": _obj({
            "path": P_PATH,
            "depth": {"type": "integer", "minimum": 1, "maximum": 6, "default": 1},
            "pattern": {"type": "string", "maxLength": 200, "description": "Glob for file names"},
            "max_entries": {"type": "integer", "minimum": 1, "maximum": 5000, "default": 500},
        }),
        "handler": tool_list_directory,
    },
    {
        "name": "read_file",
        "title": "Read file",
        "description": "Read a text file (also .gz) inside the allowed roots, by line range. "
                       "Private keys and keystores are refused, secrets are masked.",
        "inputSchema": _obj({
            "path": P_PATH,
            "offset": {"type": "integer", "minimum": 1, "default": 1, "description": "First line, 1-based"},
            "limit": {"type": "integer", "minimum": 1, "maximum": 20000, "default": 500},
            "max_bytes": {"type": "integer", "minimum": 1, "maximum": 16777216, "default": 1048576},
        }, ["path"]),
        "handler": tool_read_file,
    },
    {
        "name": "tail_file",
        "title": "Tail file",
        "description": "Last N lines of a file (log), optionally only lines matching a regex.",
        "inputSchema": _obj({
            "path": P_PATH,
            "lines": {"type": "integer", "minimum": 1, "maximum": 20000, "default": 200},
            "grep": {"type": "string", "maxLength": 1000, "description": "Python regex filter"},
            "ignore_case": {"type": "boolean", "default": True},
        }, ["path"]),
        "handler": tool_tail_file,
    },
    {
        "name": "search_logs",
        "title": "Search logs",
        "description": "Regex search over the logs of a profile (system/main_error.log, "
                       "services/<type>/<id>_access|_error|_mds.log) or over a file/directory, e.g. "
                       "/sowalogs/sowa-config.log. Newest files first. Per-request EVH/ModSecurity "
                       "files are skipped unless 'path' points into them; use find_request for those.",
        "inputSchema": _obj({
            "pattern": {"type": "string", "maxLength": 1000, "description": "Python regex"},
            "profile": P_PROFILE,
            "path": P_PATH,
            "file_glob": {"type": "string", "maxLength": 200, "description": "e.g. *_error.log*"},
            "include_rotated": {"type": "boolean", "default": False,
                                "description": "Also search rotated logs (*.log.1, *.gz)"},
            "ignore_case": {"type": "boolean", "default": True},
            "context": {"type": "integer", "minimum": 0, "maximum": 20, "default": 0},
            "max_matches": {"type": "integer", "minimum": 1, "maximum": 5000, "default": 200},
        }, ["pattern"]),
        "handler": tool_search_logs,
    },
    {
        "name": "log_error_summary",
        "title": "Error log summary",
        "description": "Summary of nginx-style error logs of a profile (or of a path such as "
                       "/sowalogs/sowa-nginx.log): counts per level and the most frequent messages "
                       "with first/last time and an example. ModSecurity events are grouped by rule "
                       "id and always included, they are often logged at [info].",
        "inputSchema": _obj({
            "profile": P_PROFILE,
            "path": P_PATH,
            "file_glob": {"type": "string", "maxLength": 200},
            "min_level": {"type": "string", "enum": LOG_LEVELS, "default": "warn"},
            "grep": {"type": "string", "maxLength": 1000},
            "lines": {"type": "integer", "minimum": 1, "maximum": 500000, "default": 20000},
            "top": {"type": "integer", "minimum": 1, "maximum": 200, "default": 15},
            "max_files": {"type": "integer", "minimum": 1, "maximum": 200, "default": 20},
        }),
        "handler": tool_log_error_summary,
    },
    {
        "name": "access_log_stats",
        "title": "Access log stats",
        "description": "HTTP status/method statistics of access logs of a profile and the most "
                       "frequent failing URLs (4xx/5xx), with an example line per status.",
        "inputSchema": _obj({
            "profile": P_PROFILE,
            "path": P_PATH,
            "file_glob": {"type": "string", "maxLength": 200},
            "lines": {"type": "integer", "minimum": 1, "maximum": 500000, "default": 20000},
            "top": {"type": "integer", "minimum": 1, "maximum": 200, "default": 15},
            "max_files": {"type": "integer", "minimum": 1, "maximum": 200, "default": 20},
        }),
        "handler": tool_access_log_stats,
    },
    {
        "name": "profile_status",
        "title": "Profile status",
        "description": "Read-only GET of the local status interface of a profile: unix socket "
                       "/sowarun/<profile>/service_profile_status.sock (SOWA 5.2.1+) or "
                       "http://127.0.0.1:<port>/status for older versions.",
        "inputSchema": _obj({
            "profile": P_PROFILE,
            "port": {"type": "integer", "minimum": 1, "maximum": 65535},
            "path": {"type": "string", "maxLength": 200, "default": "/status"},
        }),
        "handler": tool_profile_status,
    },
    {
        "name": "find_files",
        "title": "Find files",
        "description": "Find files by name glob under an allowed root, optionally by content regex "
                       "or modification time.",
        "inputSchema": _obj({
            "root": P_PATH,
            "name": {"type": "string", "maxLength": 200, "default": "*"},
            "contains": {"type": "string", "maxLength": 1000, "description": "Content regex"},
            "modified_within_minutes": {"type": "number", "minimum": 0},
            "max_depth": {"type": "integer", "minimum": 1, "maximum": 20, "default": 10},
            "max_results": {"type": "integer", "minimum": 1, "maximum": 5000, "default": 200},
        }),
        "handler": tool_find_files,
    },
    {
        "name": "check_profile_yaml",
        "title": "Check profile YAML",
        "description": "Parse a SOWA YAML file with !include resolved and report problems: missing "
                       "schema/certificate files, unknown upstream groups, duplicated ports, broken "
                       "includes. Nothing is applied.",
        "inputSchema": _obj({"path": P_PATH}, ["path"]),
        "handler": tool_validate_yaml,
    },
    {
        "name": "find_request",
        "title": "Find request",
        "description": "Everything about one request by its id (request_id / unique_id): EVH "
                       "transaction logs client_request, upstream_request, upstream_response, "
                       "client_response, ModSecurity audit records, and lines in access/error logs.",
        "inputSchema": _obj({
            "request_id": {"type": "string", "maxLength": 128},
            "profile": P_PROFILE,
            "search_logs": {"type": "boolean", "default": True},
            "max_files": {"type": "integer", "minimum": 1, "maximum": 200, "default": 20},
            "max_file_bytes": {"type": "integer", "minimum": 1024, "maximum": 4194304, "default": 65536},
        }, ["request_id"]),
        "handler": tool_find_request,
    },
]

TOOLS_BY_NAME = dict((t["name"], t) for t in TOOLS)


def tool_descriptors():
    out = []
    for t in TOOLS:
        out.append({
            "name": t["name"],
            "title": t["title"],
            "description": t["description"],
            "inputSchema": t["inputSchema"],
            "annotations": {
                "title": t["title"],
                "readOnlyHint": True,
                "destructiveHint": False,
                "idempotentHint": True,
                "openWorldHint": False,
            },
        })
    return out


def validate_arguments(schema, args):
    if args is None:
        args = {}
    if not isinstance(args, dict):
        raise RpcError(ERR_INVALID_PARAMS, "arguments must be an object")
    props = schema.get("properties", {})
    for r in schema.get("required", []):
        if r not in args:
            raise RpcError(ERR_INVALID_PARAMS, "missing required argument: %s" % r)
    for k, v in args.items():
        if k not in props:
            raise RpcError(ERR_INVALID_PARAMS, "unknown argument: %s" % k)
        ps = props[k]
        t = ps.get("type")
        ok = {
            "string": isinstance(v, str),
            "integer": isinstance(v, int) and not isinstance(v, bool),
            "number": isinstance(v, (int, float)) and not isinstance(v, bool),
            "boolean": isinstance(v, bool),
        }.get(t, True)
        if not ok:
            raise RpcError(ERR_INVALID_PARAMS, "argument %s must be %s" % (k, t))
        if t in ("integer", "number"):
            if "minimum" in ps and v < ps["minimum"]:
                raise RpcError(ERR_INVALID_PARAMS, "argument %s must be >= %s" % (k, ps["minimum"]))
            if "maximum" in ps and v > ps["maximum"]:
                raise RpcError(ERR_INVALID_PARAMS, "argument %s must be <= %s" % (k, ps["maximum"]))
        if t == "string":
            if "maxLength" in ps and len(v) > ps["maxLength"]:
                raise RpcError(ERR_INVALID_PARAMS, "argument %s is too long" % k)
            if "enum" in ps and v not in ps["enum"]:
                raise RpcError(ERR_INVALID_PARAMS, "argument %s must be one of %s" % (k, ps["enum"]))
    return args


def call_tool(name, args):
    tool = TOOLS_BY_NAME.get(name)
    if tool is None:
        raise RpcError(ERR_INVALID_PARAMS, "unknown tool: %s" % name)
    args = validate_arguments(tool["inputSchema"], args)
    try:
        text = tool["handler"](args)
        is_error = False
    except ToolError as e:
        text = "Error: %s" % e
        is_error = True
    except (OSError, IOError) as e:
        text = "Error: %s" % e
        is_error = True
    except Exception as e:  # noqa
        log("tool %s failed: %s" % (name, traceback.format_exc()))
        text = "Internal error in %s: %s" % (name, e)
        is_error = True
    if len(text) > CONFIG.max_output_chars:
        text = text[: CONFIG.max_output_chars] + \
            "\n... output truncated at %d chars, narrow the request" % CONFIG.max_output_chars
    return {"content": [{"type": "text", "text": text}], "isError": is_error}


# --------------------------------------------------------------------------
# MCP protocol
# --------------------------------------------------------------------------

def log(msg):
    sys.stderr.write("[%s] %s\n" % (time.strftime("%Y-%m-%d %H:%M:%S"), msg))
    sys.stderr.flush()


def server_info():
    return {"name": SERVER_NAME, "title": "SOWA read-only debug", "version": SERVER_VERSION}


INSTRUCTIONS = (
    "Read-only access to Platform V SOWA files. Start with sowa_overview, then profile_info "
    "for a profile. Use log_error_summary / access_log_stats for a quick picture, "
    "search_logs / tail_file to dig into logs and find_request to follow one request through "
    "EVH and ModSecurity records. Global logs: /sowalogs/sowa-config.log (configurator), "
    "sowa-nginx.log, sowa-mds.log. No tool can change anything."
)


def request_meta(params):
    if isinstance(params, dict):
        meta = params.get("_meta")
        if isinstance(meta, dict):
            return meta
    return {}


def handle_message(msg, headers=None):
    """Process one JSON-RPC message. Returns (response_or_None, http_status)."""
    if not isinstance(msg, dict):
        return error_response(None, RpcError(ERR_INVALID_REQUEST, "request must be a JSON object")), 400
    msg_id = msg.get("id")
    is_notification = "id" not in msg
    method = msg.get("method")
    if msg.get("jsonrpc") != "2.0" or not isinstance(method, str):
        if "result" in msg or "error" in msg:
            return None, 202
        return error_response(msg_id, RpcError(ERR_INVALID_REQUEST, "invalid JSON-RPC request")), 400
    if not is_notification and (msg_id is None or isinstance(msg_id, (bool, dict, list, float))):
        return error_response(None, RpcError(ERR_INVALID_REQUEST, "id must be a string or integer")), 400
    params = msg.get("params")
    if params is not None and not isinstance(params, dict):
        return error_response(msg_id, RpcError(ERR_INVALID_PARAMS, "params must be an object")), 400
    params = params or {}
    meta = request_meta(params)
    stateless = META_VERSION in meta

    try:
        if headers is not None:
            check_headers(headers, method, params, meta, stateless)
        if stateless:
            version = meta.get(META_VERSION)
            if version not in STATELESS_VERSIONS:
                raise RpcError(ERR_UNSUPPORTED_VERSION, "Unsupported protocol version",
                               {"supported": STATELESS_VERSIONS + LEGACY_VERSIONS, "requested": version},
                               http_status=400)
            caps = meta.get(META_CLIENT_CAPS, {})
            if caps is not None and not isinstance(caps, dict):
                raise RpcError(ERR_INVALID_PARAMS, "clientCapabilities must be an object", http_status=400)
        if is_notification:
            return None, 202
        result = dispatch(method, params, stateless)
        if stateless:
            result = dict([("resultType", "complete")] + list(result.items()))
        return {"jsonrpc": "2.0", "id": msg_id, "result": result}, 200
    except RpcError as e:
        if is_notification:
            return None, e.http_status if e.http_status != 200 else 202
        return error_response(msg_id, e), e.http_status


def error_response(msg_id, err):
    return {"jsonrpc": "2.0", "id": msg_id, "error": err.to_json()}


def dispatch(method, params, stateless):
    if method == "server/discover":
        return {
            "supportedVersions": STATELESS_VERSIONS + LEGACY_VERSIONS,
            "capabilities": {"tools": {}},
            "instructions": INSTRUCTIONS,
            "ttlMs": 3600000,
            "cacheScope": "private",
            "_meta": {META_SERVER_INFO: server_info()},
        }
    if method == "initialize":
        requested = params.get("protocolVersion")
        if requested in LEGACY_VERSIONS:
            version = requested
        else:
            version = LEGACY_VERSIONS[0]
        return {
            "protocolVersion": version,
            "capabilities": {"tools": {"listChanged": False}},
            "serverInfo": server_info(),
            "instructions": INSTRUCTIONS,
        }
    if method == "ping":
        return {}
    if method == "tools/list":
        result = {"tools": tool_descriptors()}
        if stateless:
            result["ttlMs"] = 3600000
            result["cacheScope"] = "private"
        return result
    if method == "tools/call":
        name = params.get("name")
        if not isinstance(name, str):
            raise RpcError(ERR_INVALID_PARAMS, "params.name is required")
        for forbidden in ("task", "inputResponses", "requestState"):
            if forbidden in params:
                raise RpcError(ERR_INVALID_PARAMS, "params.%s is not supported" % forbidden)
        return call_tool(name, params.get("arguments") or {})
    raise RpcError(ERR_METHOD_NOT_FOUND, "Method not found: %s" % method)


def decode_header_value(v):
    if v is None:
        return None
    if v.startswith("=?base64?") and v.endswith("?="):
        try:
            return base64.b64decode(v[len("=?base64?"):-2]).decode("utf-8")
        except (ValueError, UnicodeDecodeError):
            raise RpcError(ERR_HEADER_MISMATCH, "invalid base64 header value", http_status=400)
    return v


def check_headers(headers, method, params, meta, stateless):
    hv = headers.get("mcp-protocol-version")
    if stateless:
        if hv is None:
            raise RpcError(ERR_HEADER_MISMATCH, "MCP-Protocol-Version header is required", http_status=400)
        if hv != meta.get(META_VERSION):
            raise RpcError(ERR_HEADER_MISMATCH,
                           "MCP-Protocol-Version header does not match _meta protocolVersion",
                           http_status=400)
        hm = headers.get("mcp-method")
        if hm is None or hm != method:
            raise RpcError(ERR_HEADER_MISMATCH, "Mcp-Method header must equal method", http_status=400)
        if method == "tools/call":
            hn = decode_header_value(headers.get("mcp-name"))
            if hn is None or hn != params.get("name"):
                raise RpcError(ERR_HEADER_MISMATCH, "Mcp-Name header must equal params.name",
                               http_status=400)
    else:
        if hv is not None and hv not in LEGACY_VERSIONS and method != "initialize":
            raise RpcError(ERR_UNSUPPORTED_VERSION, "Unsupported protocol version",
                           {"supported": STATELESS_VERSIONS + LEGACY_VERSIONS, "requested": hv},
                           http_status=400)
        hm = headers.get("mcp-method")
        if hm is not None and hm != method:
            raise RpcError(ERR_HEADER_MISMATCH, "Mcp-Method header must equal method", http_status=400)


# --------------------------------------------------------------------------
# stdio transport
# --------------------------------------------------------------------------

def run_stdio():
    log("%s %s on stdio, roots: %s" % (SERVER_NAME, SERVER_VERSION, ", ".join(CONFIG.roots)))
    stdin = sys.stdin.buffer
    stdout = sys.stdout.buffer
    lock = threading.Lock()
    for raw in stdin:
        line = raw.strip()
        if not line:
            continue
        try:
            msg = json.loads(decode(line))
        except ValueError:
            resp = error_response(None, RpcError(ERR_PARSE, "Parse error"))
        else:
            if isinstance(msg, list):
                resp = error_response(None, RpcError(ERR_INVALID_REQUEST, "batch is not supported"))
            else:
                resp, _ = handle_message(msg)
        if resp is not None:
            data = json.dumps(resp, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            with lock:
                stdout.write(data + b"\n")
                stdout.flush()


# --------------------------------------------------------------------------
# Streamable HTTP transport (POST only, JSON responses)
# --------------------------------------------------------------------------

class ThreadingHTTPServer(ThreadingMixIn, HTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def make_handler(path, token, allowed_origins):
    class Handler(BaseHTTPRequestHandler):
        server_version = "%s/%s" % (SERVER_NAME, SERVER_VERSION)
        sys_version = ""
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt, *a):
            log("%s %s" % (self.address_string(), fmt % a))

        def _send(self, status, body=None, extra_headers=None):
            data = b""
            if body is not None:
                data = json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            self.send_response(status)
            if body is not None:
                self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            for k, v in (extra_headers or {}).items():
                self.send_header(k, v)
            self.end_headers()
            if data:
                self.wfile.write(data)

        def _rpc_error(self, status, code, message, extra_headers=None):
            self._send(status, error_response(None, RpcError(code, message)), extra_headers)

        def _not_allowed(self):
            self._send(405, None, {"Allow": "POST"})

        do_GET = do_DELETE = do_PUT = do_PATCH = do_HEAD = do_OPTIONS = _not_allowed

        def do_POST(self):
            if self.path.split("?")[0] != path:
                self._send(404, error_response(None, RpcError(ERR_INVALID_REQUEST, "not found")))
                return
            origin = self.headers.get("Origin")
            if origin and origin not in allowed_origins:
                self._rpc_error(403, ERR_INVALID_REQUEST, "origin not allowed")
                return
            if token:
                auth = self.headers.get("Authorization", "")
                if auth != "Bearer " + token:
                    self._rpc_error(401, ERR_INVALID_REQUEST, "unauthorized",
                                    {"WWW-Authenticate": 'Bearer realm="sowa-mcp"'})
                    return
            ctype = (self.headers.get("Content-Type") or "").split(";")[0].strip().lower()
            if ctype != "application/json":
                self._rpc_error(415, ERR_INVALID_REQUEST, "Content-Type must be application/json")
                return
            try:
                length = int(self.headers.get("Content-Length") or "0")
            except ValueError:
                length = -1
            if length < 0:
                self._rpc_error(400, ERR_INVALID_REQUEST, "invalid Content-Length")
                return
            if length > MAX_BODY_BYTES:
                self._rpc_error(413, ERR_INVALID_REQUEST, "request body is too large")
                return
            body = self.rfile.read(length)
            try:
                msg = json.loads(decode(body))
            except ValueError:
                self._send(400, error_response(None, RpcError(ERR_PARSE, "Parse error")))
                return
            if isinstance(msg, list):
                self._rpc_error(400, ERR_INVALID_REQUEST, "batch is not supported")
                return
            headers = dict((k.lower(), v) for k, v in self.headers.items())
            resp, status = handle_message(msg, headers)
            if resp is None:
                self._send(status if status != 200 else 202)
            else:
                self._send(status, resp)

    return Handler


def run_http(host, port, path, token, allowed_origins):
    if host not in ("127.0.0.1", "localhost", "::1") and not token:
        log("WARNING: listening on %s without --token / SOWA_MCP_TOKEN; logs become readable "
            "by anyone who can reach this port" % host)
    httpd = ThreadingHTTPServer((host, port), make_handler(path, token, allowed_origins))
    log("%s %s on http://%s:%d%s, roots: %s" % (
        SERVER_NAME, SERVER_VERSION, host, port, path, ", ".join(CONFIG.roots)))
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()


# --------------------------------------------------------------------------
# Self test (builds a fake SOWA tree in a temp dir, no network)
# --------------------------------------------------------------------------

def self_test():
    import shutil
    import tempfile

    tmp = tempfile.mkdtemp(prefix="sowa-mcp-test-")
    try:
        sowa = os.path.join(tmp, "sowa")
        logs = os.path.join(tmp, "sowalogs")
        run = os.path.join(tmp, "sowarun")
        outside = os.path.join(tmp, "outside")
        pdir = os.path.join(sowa, "profile_storage", "custom", "json_validation")
        os.makedirs(os.path.join(pdir, "schemes"))
        os.makedirs(os.path.join(logs, "json_validation", "services", "service_http_proxy"))
        os.makedirs(os.path.join(run, "json_validation"))
        os.makedirs(outside)
        with open(os.path.join(outside, "secret.txt"), "w") as f:
            f.write("top secret\n")
        os.symlink(os.path.join(outside, "secret.txt"), os.path.join(pdir, "escape.txt"))
        with open(os.path.join(pdir, "server.key"), "w") as f:
            f.write("-----BEGIN PRIVATE KEY-----\nAAA\n-----END PRIVATE KEY-----\n")
        with open(os.path.join(pdir, "schemes", "postReq.json"), "w") as f:
            f.write('{"type": "object"}\n')
        with open(os.path.join(pdir, "json_validation.yml"), "w") as f:
            f.write(
                "profile: json_validation\nversion: 2.0.3\nsystem:\n  wrk_count: 1\n"
                "  conn_count: 4096\n  optional:\n    log_level: error\n"
                "service:\n  service_http_proxy:\n   - id: 1\n     listen:\n      - port: 11111\n"
                "     url: ^/validateMe  # comment\n     allowed_queries:\n       - method: get\n"
                "       - method: post\n     validators:\n       validator_json:\n         request:\n"
                "          - method: post\n            schema: schemes/postReq.json\n"
                "         response:\n          - method: get\n            schema: schemes/getResp.json\n"
                "     upstream_group_id: back_1\n     upstream_groups:\n      - id: back_2\n"
                "        servers:\n         - server: 127.0.0.1:10025\n"
                "     auth:\n       password: \"s3cr3t\"\n")
        err_log = os.path.join(logs, "json_validation", "services", "service_http_proxy",
                               "1_error.log")
        with open(err_log, "w") as f:
            for i in range(5):
                f.write("2026/12/10 07:0%d:00 [error] 123#0: *%d json validation failed: "
                        "field 'data' is required, client: 10.0.0.%d, server: , request: "
                        "\"POST /validateMe HTTP/1.1\"\n" % (i, i, i))
            f.write("2026/12/10 07:09:00 [warn] 123#0: upstream response is buffered\n")
        acc_log = os.path.join(logs, "json_validation", "services", "service_http_proxy",
                               "1_access.log")
        with open(acc_log, "w") as f:
            for i in range(10):
                code = 200 if i % 3 else 403
                f.write('10.0.0.1 - - [10/Dec/2026:07:00:0%d +0300] "POST /validateMe HTTP/1.1" '
                        '%d 12 "-" "curl/8" Authorization: Bearer abc%d\n' % (i, code, i))
        with gzip.open(acc_log + ".1.gz", "wb") as f:
            f.write(b'10.0.0.2 - - [09/Dec/2026:07:00:00 +0300] "GET /old HTTP/1.1" 502 0 "-" "-"\n')

        # Layout from the SOWA 6.1 administration/developer guides.
        gen = os.path.join(sowa, "evh_profile")
        for sub in ("system", "services/service_http_proxy_api", "cert/private/api", "common/json"):
            os.makedirs(os.path.join(gen, sub))
        with open(os.path.join(gen, "cert", "private", "api", "server.pem"), "w") as f:
            f.write("-----BEGIN RSA PRIVATE KEY-----\nMIIB\n-----END RSA PRIVATE KEY-----\n")
        with open(os.path.join(gen, "system", "sowa.conf"), "w") as f:
            f.write("worker_processes 1;\n")
        with open(os.path.join(gen, "system", "bundle.txt"), "w") as f:
            f.write("cert\n-----BEGIN PRIVATE KEY-----\nMIIE\n-----END PRIVATE KEY-----\n")
        src = os.path.join(tmp, "proxies")
        os.makedirs(os.path.join(src, "services"))
        with open(os.path.join(src, "evh.yml"), "w") as f:
            f.write("profile: evh_profile\nversion: 2.0.3\nsystem:\n  wrk_count: 1\n"
                    "service:\n  !include: services/api.yml\n")
        with open(os.path.join(src, "services", "api.yml"), "w") as f:
            f.write("service_http_proxy:\n  - id: api\n    url: ^/api\n    listen:\n      - port: 9443\n"
                    "    upstream_group_id: g1\n    upstream_groups:\n      - id: g1\n        servers:\n"
                    "          - server: 10.1.1.1:8080\n")
        elog = os.path.join(logs, "evh_profile")
        svc = os.path.join(elog, "services", "service_http_proxy")
        for stage in EVH_STAGES:
            os.makedirs(os.path.join(svc, "api", stage))
            with open(os.path.join(svc, "api", stage, "req-42.log"), "w") as f:
                f.write('{"stage": "%s", "headers": {"Authorization": "Bearer zzz"}}\n' % stage)
        os.makedirs(os.path.join(svc, "api_mds", "20261210"))
        with open(os.path.join(svc, "api_mds", "20261210", "20261210-070000-req-42"), "w") as f:
            f.write('{"transaction": {"unique_id": "req-42"}}\n')
        os.makedirs(os.path.join(elog, "system"))
        with open(os.path.join(elog, "system", "main_error.log"), "w") as f:
            f.write("2026/12/10 07:00:00 [notice] 1#1: start worker processes\n")
        with open(os.path.join(svc, "api_error.log"), "w") as f:
            for i in range(3):
                f.write('2026/12/10 07:00:0%d [info] 30085#30085: *3%d [client unix:] ModSecurity: '
                        'Access denied with code 403 (phase 2). Matched "Operator `Rx\'" [file "/x"] '
                        '[id "3553"] [msg "COMODO WAF: SQLmap attack detected"] [unique_id "req-4%d"], '
                        'client: unix:, server: localhost, request: "POST /api HTTP/1.1"\n' % (i, i, i))
        with open(os.path.join(svc, "api_access.log"), "w") as f:
            f.write('10.0.0.9 - - [10/Dec/2026:07:00:00 +0300] "POST /api HTTP/1.1" 403 0 "-" "-" req-42\n')
        with open(os.path.join(logs, "sowa-config.log"), "w") as f:
            f.write("ERROR: Failed to configure profile: File \"/sowa/profile_storage/custom/p/x.yml\" "
                    "does not exist!\n")

        sock_path = os.path.join(run, "json_validation", "service_profile_status.sock")
        srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        srv.bind(sock_path)
        srv.listen(1)

        def status_server():
            conn, _ = srv.accept()
            conn.recv(4096)
            body = b'{"connections":{"active":3}}'
            conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: "
                         + str(len(body)).encode() + b"\r\n\r\n" + body)
            conn.close()

        th = threading.Thread(target=status_server)
        th.daemon = True
        th.start()

        global CONFIG
        ns = build_parser().parse_args([
            "--sowa-root", sowa, "--logs-root", logs, "--run-root", run,
            "--install-root", os.path.join(tmp, "usr-local-sowa"), "--extra-root", src])
        CONFIG = Config(ns)

        failures = []

        def check(name, cond, detail=""):
            print("%s %s%s" % ("ok  " if cond else "FAIL", name, (" -- " + detail) if not cond else ""))
            if not cond:
                failures.append(name)

        def call(method, params=None, headers=None, msg_id=1):
            msg = {"jsonrpc": "2.0", "id": msg_id, "method": method}
            if params is not None:
                msg["params"] = params
            return handle_message(msg, headers)

        meta = {META_VERSION: PROTOCOL_2026, META_CLIENT_CAPS: {}}

        def call26(name, arguments):
            params = {"name": name, "arguments": arguments, "_meta": meta}
            h = {"mcp-protocol-version": PROTOCOL_2026, "mcp-method": "tools/call", "mcp-name": name}
            resp, status = call("tools/call", params, h)
            return resp, status

        def text(resp):
            return resp["result"]["content"][0]["text"]

        r, s = call("server/discover", {"_meta": meta},
                    {"mcp-protocol-version": PROTOCOL_2026, "mcp-method": "server/discover"})
        check("discover", s == 200 and r["result"]["resultType"] == "complete"
              and r["result"]["capabilities"] == {"tools": {}}, str(r))
        r, s = call("initialize", {"protocolVersion": "2025-11-25", "capabilities": {},
                                   "clientInfo": {"name": "t", "version": "1"}})
        check("initialize legacy", r["result"]["protocolVersion"] == "2025-11-25", str(r))
        r, s = call("tools/list")
        check("tools/list", len(r["result"]["tools"]) == len(TOOLS)
              and all(t["annotations"]["readOnlyHint"] for t in r["result"]["tools"]))
        r, s = call("tools/list", {"_meta": meta},
                    {"mcp-protocol-version": PROTOCOL_2026, "mcp-method": "tools/list"})
        check("tools/list 2026 cacheable", r["result"].get("resultType") == "complete"
              and "ttlMs" in r["result"] and r["result"].get("cacheScope") == "private", str(r))
        r, s = call("server/discover", {"_meta": {META_VERSION: "2099-01-01", META_CLIENT_CAPS: {}}},
                    {"mcp-protocol-version": "2099-01-01", "mcp-method": "server/discover"})
        check("unsupported version", s == 400 and r["error"]["code"] == ERR_UNSUPPORTED_VERSION, str(r))
        r, s = call("tools/call", {"name": "sowa_overview", "arguments": {}, "_meta": meta},
                    {"mcp-protocol-version": PROTOCOL_2026, "mcp-method": "tools/call",
                     "mcp-name": "list_profiles"})
        check("Mcp-Name mismatch", s == 400 and r["error"]["code"] == ERR_HEADER_MISMATCH, str(r))
        r, s = call("resources/list", {})
        check("unknown method", r["error"]["code"] == ERR_METHOD_NOT_FOUND)

        r, s = call26("sowa_overview", {})
        check("overview", "json_validation" in text(r), text(r))
        r, s = call26("profile_info", {"profile": "json_validation"})
        t = text(r)
        check("profile_info parsed", '"port 11111' not in t and "11111" in t and "validator_json" in t, t)
        check("profile_info finds missing schema", "getResp.json" in t and "not found" in t, t)
        check("profile_info finds bad upstream", "back_1" in t and "not declared" in t, t)
        r, s = call26("get_profile_config", {"profile": "json_validation"})
        check("config redacted", "s3cr3t" not in text(r) and "password: ***" in text(r), text(r))
        r, s = call26("read_file", {"path": os.path.join(pdir, "escape.txt")})
        check("symlink escape denied", r["result"]["isError"] and "outside" in text(r), text(r))
        r, s = call26("read_file", {"path": os.path.join(pdir, "server.key")})
        check("private key denied", r["result"]["isError"] and "protected" in text(r), text(r))
        r, s = call26("read_file", {"path": "/etc/passwd"})
        check("outside root denied", r["result"]["isError"], text(r))
        r, s = call26("read_file", {"path": "profile_storage/custom/json_validation/../../../../outside/secret.txt"})
        check("traversal denied", r["result"]["isError"], text(r))
        r, s = call26("list_directory", {"path": sowa, "depth": 4})
        check("list_directory", "json_validation.yml" in text(r) and "[protected]" in text(r), text(r))
        r, s = call26("tail_file", {"path": err_log, "lines": 2})
        check("tail_file", text(r).count("\n") == 2 and "[warn]" in text(r), text(r))
        r, s = call26("search_logs", {"profile": "json_validation", "pattern": "10\\.0\\.0\\.3"})
        check("search_logs", "1 match" in text(r), text(r))
        r, s = call26("search_logs", {"profile": "json_validation", "pattern": "/old",
                                      "include_rotated": True})
        check("search rotated gz", "1 match" in text(r), text(r))
        r, s = call26("log_error_summary", {"profile": "json_validation"})
        check("error summary", "x5" in text(r) and "error=5" in text(r), text(r))
        r, s = call26("access_log_stats", {"profile": "json_validation"})
        check("access stats", "403=4" in text(r) and "200=6" in text(r) and "abc" not in text(r), text(r))
        r, s = call26("profile_status", {"profile": "json_validation"})
        check("status socket", '"active": 3' in text(r), text(r))
        r, s = call26("find_files", {"root": sowa, "name": "*.json"})
        check("find_files", "postReq.json" in text(r), text(r))
        r, s = call26("read_file", {"path": err_log, "unknown": 1})
        check("unknown argument rejected", s == 400 or r.get("error", {}).get("code") == ERR_INVALID_PARAMS,
              str(r))
        r, s = call26("read_file", {"path": os.path.join(gen, "cert", "private", "api", "server.pem")})
        check("cert/private denied", r["result"]["isError"] and "protected" in text(r), text(r))
        r, s = call26("read_file", {"path": os.path.join(gen, "system", "bundle.txt")})
        check("private key content denied", r["result"]["isError"] and "private key" in text(r), text(r))
        r, s = call26("search_logs", {"path": os.path.join(gen, "system"), "pattern": "MII"})
        check("search skips private key file", "MIIE" not in text(r), text(r))
        r, s = call26("read_file", {"path": os.path.join(gen, "system", "sowa.conf")})
        check("generated config readable", "worker_processes" in text(r), text(r))
        r, s = call26("sowa_overview", {})
        t = text(r)
        check("overview generated + global logs", "evh_profile" in t and "configured" in t
              and "sowa-config.log" in t, t)
        r, s = call26("profile_info", {"profile": "evh_profile"})
        t = text(r)
        check("profile_info resolves !include", "9443" in t and "api.yml" in t and "10.1.1.1:8080" in t, t)
        check("profile_info EVH dirs", "client_request" in t and "evh_transaction_dirs" in t, t)
        check("profile_info no transaction files in log list", "req-42" not in t, t)
        r, s = call26("check_profile_yaml", {"path": os.path.join(src, "evh.yml")})
        check("check_profile_yaml include", "api.yml" in text(r) and "service_http_proxy" in text(r), text(r))
        r, s = call26("log_error_summary", {"profile": "evh_profile"})
        t = text(r)
        check("modsecurity grouped at info", "x3" in t and "rule 3553" in t and "SQLmap" in t, t)
        r, s = call26("find_request", {"request_id": "req-42"})
        t = text(r)
        check("find_request EVH order", t.find("[client_request]") < t.find("[upstream_request]")
              < t.find("[upstream_response]") < t.find("[client_response]") and "[modsecurity]" in t, t)
        check("find_request logs + redaction", "api_access.log" in t and "zzz" not in t, t)
        r, s = call26("find_request", {"request_id": "../etc"})
        check("find_request rejects bad id", r["result"]["isError"], text(r))
        r, s = call26("log_error_summary", {"path": os.path.join(logs, "sowa-config.log")})
        check("global log readable", "unparsed lines: 1" in text(r), text(r))
        doc = parse_yaml("s:\n  p:\n  !include: a.yml\n  - id: b\n  q:\n  !include: c.yml\n  m: 1\n")
        check("yaml !include in sequence", doc == {"s": {"p": [{"!include": "a.yml"}, {"id": "b"}],
                                                         "q": [{"!include": "c.yml"}], "m": 1}}, str(doc))
        doc = parse_yaml("a:\n- x\n- y: 1\n  z: [1, 'b']\nb: |\n  line1\n  line2\nc: \"q: x\"\n")
        check("yaml subset", doc == {"a": ["x", {"y": 1, "z": [1, "b"]}], "b": "line1\nline2", "c": "q: x"},
              str(doc))
        srv.close()
        print("\n%s" % ("ALL OK" if not failures else "FAILED: %s" % ", ".join(failures)))
        return 0 if not failures else 1
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


# --------------------------------------------------------------------------
# Entry point
# --------------------------------------------------------------------------

def build_parser():
    env = os.environ.get
    p = argparse.ArgumentParser(
        description="Read-only MCP server for Platform V SOWA logs and profiles (stdlib only).")
    p.add_argument("--http", action="store_true", help="serve Streamable HTTP instead of stdio")
    p.add_argument("--host", default=env("SOWA_MCP_HOST", "127.0.0.1"))
    p.add_argument("--port", type=int, default=int(env("SOWA_MCP_PORT", "8765")))
    p.add_argument("--path", default=env("SOWA_MCP_PATH", "/mcp"), help="HTTP endpoint path")
    p.add_argument("--token", default=env("SOWA_MCP_TOKEN"),
                   help="require 'Authorization: Bearer <token>' (env SOWA_MCP_TOKEN)")
    p.add_argument("--allow-origin", action="append", default=[],
                   help="allowed browser Origin (repeatable); requests with other Origin get 403")
    p.add_argument("--sowa-root", default=env("SOWA_ROOT", "/sowa"))
    p.add_argument("--logs-root", default=env("SOWA_LOGS_ROOT", "/sowalogs"))
    p.add_argument("--run-root", default=env("SOWA_RUN_ROOT", "/sowarun"))
    p.add_argument("--install-root", default=env("SOWA_INSTALL_ROOT", "/usr/local/sowa"))
    p.add_argument("--extra-root", action="append",
                   default=[x for x in (env("SOWA_MCP_EXTRA_ROOTS") or "").split(":") if x],
                   help="additional readable directory, e.g. sowacfg 'proxies' (repeatable)")
    p.add_argument("--deny", action="append", default=[],
                   help="additional file name glob that must never be read (repeatable)")
    p.add_argument("--no-redact", action="store_true", help="do not mask passwords/tokens in output")
    p.add_argument("--no-status", action="store_true", help="disable the profile_status tool")
    p.add_argument("--max-output-chars", type=int, default=200000)
    p.add_argument("--max-scan-mb", type=int, default=256,
                   help="max bytes scanned per log search/summary")
    p.add_argument("--self-test", action="store_true", help="run built-in tests and exit")
    p.add_argument("--version", action="version", version="%s %s" % (SERVER_NAME, SERVER_VERSION))
    return p


def main(argv=None):
    global CONFIG
    args = build_parser().parse_args(argv)
    if args.self_test:
        return self_test()
    CONFIG = Config(args)
    if args.http:
        run_http(args.host, args.port, args.path, args.token, set(args.allow_origin))
    else:
        run_stdio()
    return 0


if __name__ == "__main__":
    sys.exit(main())
