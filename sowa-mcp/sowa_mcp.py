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

Where things are looked up: every allowed root is indexed the same way, at any
depth (--max-depth), nothing about nesting or folder names is hardcoded:
  roots      --cfg-root (home of user sowacfg, /sowacfg), --logs-root (/sowalogs),
             --sowa-root (/sowa), --run-root (/sowarun), --install-root
             (/usr/local/sowa), --extra-root, and automatically every existing
             /sowa*, /opt/sowa*, /usr/local/sowa*, /etc/sowa*, /var/log/sowa*,
             /var/lib/sowa*, /run/sowa*, /home/sowa*, /data/sowa* and homes of
             sowa* users (--no-auto-roots to disable)
  configs    any YAML with a top-level "profile: <name>"; <name>/system/sowa.conf
  profile    any directory named <name>; the ones with logs below are its log
             dirs; files named <name>_*.log belong to it too; dirs with system/ or
             services/ holding logs, and top-level dirs of a logs root, are
             reported as profiles guessed from logs
  runtime    *.pid and *.sock in profile dirs or with the profile in their path
  requests   EVH stage dirs, *_mds and dirs with >2000 files are counted, not listed

Any cert/private directory and any file containing a PEM private key are never
returned.

Examples:
  python3 sowa_mcp.py                                   # stdio
  python3 sowa_mcp.py --http --port 8765                # http://127.0.0.1:8765/mcp
  SOWA_MCP_TOKEN=secret python3 sowa_mcp.py --http --host 0.0.0.0
  python3 sowa_mcp.py --cfg-root /home/sowacfg --logs-root /sowalogs --no-status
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
SERVER_VERSION = "1.3.0"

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

def default_cfg_roots():
    found = []
    try:
        import pwd
        found.append(pwd.getpwnam("sowacfg").pw_dir)
    except (ImportError, KeyError):
        pass
    found += ["/sowacfg", "/home/sowacfg"]
    out = []
    for p in found:
        if p and os.path.isdir(p) and os.path.realpath(p) not in [os.path.realpath(x) for x in out]:
            out.append(p)
    return out or ["/home/sowacfg"]


def _split_paths(value):
    return [x for x in (value or "").split(":") if x]


AUTO_ROOT_GLOBS = ("/sowa*", "/opt/sowa*", "/usr/local/sowa*", "/etc/sowa*", "/var/log/sowa*",
                   "/var/lib/sowa*", "/var/run/sowa*", "/run/sowa*", "/home/sowa*", "/data/sowa*")


def auto_roots():
    """Every directory that looks like it belongs to SOWA: /sowa*, /opt/sowa*, homes of sowa* users..."""
    import glob
    found = []
    for pattern in AUTO_ROOT_GLOBS:
        found += sorted(glob.glob(pattern))
    try:
        import pwd
        for pw in pwd.getpwall():
            if pw.pw_name.lower().startswith("sowa") and pw.pw_dir not in ("/", ""):
                found.append(pw.pw_dir)
    except ImportError:
        pass
    return [p for p in found if os.path.isdir(p)]


def guess_root_kind(path):
    name = os.path.basename(path.rstrip(os.sep)).lower()
    if "log" in path.lower():
        return "logs"
    if "run" in name:
        return "run"
    if "cfg" in name or "conf" in name:
        return "cfg"
    return "sowa"


class Config(object):
    def __init__(self, args):
        self.cfg_roots = [os.path.abspath(p) for p in (args.cfg_root or default_cfg_roots())]
        self.logs_roots = [os.path.abspath(p) for p in (args.logs_root or ["/sowalogs"])]
        self.sowa_root = os.path.abspath(args.sowa_root)
        self.run_root = os.path.abspath(args.run_root)
        self.install_root = os.path.abspath(args.install_root)
        self.extra_roots = [os.path.abspath(p) for p in (args.extra_root or [])]
        self.max_depth = args.max_depth
        self.max_index_files = args.max_index_files
        # real path -> kinds; every root is indexed the same way, kinds only label the output
        # and mark where top-level directories may be taken for profile log directories.
        self.root_kinds = collections.OrderedDict()

        def add(path, kind):
            real = os.path.realpath(path)
            kinds = self.root_kinds.setdefault(real, [])
            if kind not in kinds:
                kinds.append(kind)

        for p in self.cfg_roots:
            add(p, "cfg")
        for p in self.logs_roots:
            add(p, "logs")
        add(self.sowa_root, "sowa")
        add(self.run_root, "run")
        add(self.install_root, "install")
        for p in self.extra_roots:
            add(p, "extra")
        if not args.no_auto_roots:
            for p in auto_roots():
                if os.path.realpath(p) not in self.root_kinds:
                    add(p, guess_root_kind(p))
        self.roots = list(self.root_kinds)
        self.logs_roots = [r for r, k in self.root_kinds.items() if "logs" in k]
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
        candidates = [os.path.join(r, p) for r in CONFIG.roots]
        p = next((c for c in candidates if os.path.lexists(c)), candidates[0])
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


PROFILE_LINE_RE = re.compile(r"(?m)^profile:[ \t]*[\"']?([A-Za-z0-9_.@-]+)[\"']?[ \t]*(?:#.*)?$")
LOG_FILE_RE = re.compile(r"(?i)(\.(log|debug|err|out)(\.\d+)?(\.gz)?$|\.log[._-]|_log$)")
# Directory names that are part of a profile layout, never a profile name by themselves.
STRUCTURAL_DIRS = frozenset(EVH_STAGES) | frozenset([
    "system", "services", "service", "common", "cert", "certs", "public", "private", "ca",
    "trusted", "logs", "log", "tmp", "temp", "schemes", "schemas", "custom", "storage",
    "profile_storage", "backup", "restored", "distrib", "lost+found", "archive", "old",
    "sowa", "sowalogs", "sowacfg", "sowarun", "proxies", "json", "xml", "lua", "conf",
    "service_http_proxy", "service_main_proxy", "service_tcp_proxy", "service_udp_proxy",
    "service_http_server", "service_grpc_proxy",
])
LOG_LAYOUT_MARKERS = frozenset(["system", "services", "service"])
SKIP_DIRS = frozenset([".git", "__pycache__", "lost+found", "node_modules", ".cache"])
TRANSACTION_DIR_FILES = 2000
INDEX_TTL = 30.0
MAX_CONFIG_BYTES = 4 * 1024 * 1024

_index_lock = threading.Lock()
_index_cache = {"time": 0.0, "data": None}


def _is_transaction_dir_name(name):
    return name in EVH_STAGES or name.endswith("_mds")


def _inside(path, dirs):
    return any(_under(path, d) for d in dirs)


def _topmost(dirs):
    out = []
    for d in sorted(set(dirs), key=lambda x: (x.count(os.sep), x)):
        if not _inside(d, out):
            out.append(d)
    return out


def _index_walk(top, budget):
    """Bounded os.walk: depth limit, global file budget, protected and per-request dirs pruned."""
    top_depth = top.rstrip(os.sep).count(os.sep)
    for dirpath, dirnames, filenames in os.walk(top, followlinks=False):
        depth = dirpath.count(os.sep) - top_depth
        keep, tx = [], []
        for d in sorted(dirnames):
            full = os.path.join(dirpath, d)
            if d in SKIP_DIRS or is_denied_name(full) or d.lower() in DENY_DIR_NAMES:
                continue
            (tx if _is_transaction_dir_name(d) else keep).append(d)
        dirnames[:] = keep if depth < CONFIG.max_depth else []
        budget["left"] -= len(filenames) + 1
        if budget["left"] < 0:
            budget["truncated"] = True
            return
        yield dirpath, dirnames, tx, filenames, depth


def _yaml_profile_name(path):
    try:
        st = os.lstat(path)
        if not stat.S_ISREG(st.st_mode) or st.st_size > MAX_CONFIG_BYTES:
            return None
        with open(path, "rb") as f:
            head = f.read(16384)
    except OSError:
        return None
    if contains_private_key(head):
        return None
    m = PROFILE_LINE_RE.search(decode(head))
    return m.group(1) if m else None


def build_index():
    """Find profiles by content, not by fixed paths. Every allowed root is indexed the same way.

    * profile config: any YAML, at any depth, with a top-level `profile: <name>` line;
    * generated profile: `<name>/system/sowa.conf`;
    * profile directories: directories named exactly like the profile, at any depth;
    * profile logs: those of the profile directories that have log files below them, plus log
      files named `<profile>_...`; directories that look like a SOWA log tree (system/,
      services/ with logs) and top-level directories of logs roots are reported as profiles
      guessed from logs;
    * per-request directories (EVH stages, *_mds, very large dirs) are counted, not listed.
    """
    budget = {"left": CONFIG.max_index_files, "truncated": False}
    started = time.time()
    roots = [r for r in CONFIG.roots if os.path.isdir(r)]
    root_set = set(roots)
    configs = collections.OrderedDict()
    named_dirs = {}
    log_files = []
    sockets, pids, special = [], [], []
    generated = set()
    transactions = []
    dir_records = []
    for root in roots:
        kinds = CONFIG.root_kinds.get(root, [])
        for dirpath, dirnames, tx, filenames, depth in _index_walk(root, budget):
            # nested roots are walked on their own, with their own depth and kinds
            dirnames[:] = [d for d in dirnames if os.path.join(dirpath, d) not in root_set]
            transactions.extend(os.path.join(dirpath, d) for d in tx)
            if depth > 0:
                named_dirs.setdefault(os.path.basename(dirpath), []).append(dirpath)
            if len(filenames) > TRANSACTION_DIR_FILES:
                transactions.append(dirpath)
                continue
            dir_records.append((dirpath, frozenset(dirnames) | frozenset(tx), depth, kinds))
            for fn in filenames:
                path = os.path.join(dirpath, fn)
                low = fn.lower()
                if is_denied_name(path):
                    continue
                if low.endswith(".sock"):
                    sockets.append(path)
                elif low.endswith(".pid"):
                    pids.append(path)
                elif low in ("profiles.yml", "profiles.yaml", "settings.yml", "settings.yaml"):
                    special.append(path)
                elif low.endswith((".yml", ".yaml")):
                    name = _yaml_profile_name(path)
                    if name:
                        configs.setdefault(name, []).append(path)
                elif LOG_FILE_RE.search(fn):
                    log_files.append(path)
                elif fn == "sowa.conf" and os.path.basename(dirpath) == "system" and depth > 1:
                    name = os.path.basename(os.path.dirname(dirpath))
                    if check_name_ok(name):
                        generated.add(name)

    with_logs = set()
    for f in log_files + transactions:
        d = os.path.dirname(f) if f in log_files else f
        while d not in with_logs and d not in root_set and len(d) > 1:
            with_logs.add(d)
            d = os.path.dirname(d)

    profiles = collections.OrderedDict()

    def prof(name):
        if name not in profiles:
            profiles[name] = collections.OrderedDict([
                ("name", name), ("found_by", []), ("config_files", []), ("dirs", []),
                ("log_dirs", []), ("log_files", []), ("status_socket", None),
                ("sockets", []), ("pid_files", []),
            ])
        return profiles[name]

    for name in sorted(configs):
        p = prof(name)
        p["found_by"].append("config")
        p["config_files"] = configs[name]
    for name in sorted(generated):
        prof(name)["found_by"].append("generated (system/sowa.conf)")

    def log_dirs_for(name):
        return _topmost(d for d in named_dirs.get(name, []) if d in with_logs)

    claimed = []
    for name, p in profiles.items():
        p["log_dirs"] = log_dirs_for(name)
        claimed += p["log_dirs"]

    def guess(dirpath, how):
        name = os.path.basename(dirpath)
        if name in profiles and profiles[name]["log_dirs"]:
            return
        p = prof(name)
        p["found_by"].append(how)
        p["log_dirs"] = log_dirs_for(name) or [dirpath]
        claimed.extend(p["log_dirs"])

    for dirpath, children, depth, kinds in dir_records:
        name = os.path.basename(dirpath)
        if depth == 0 or name in STRUCTURAL_DIRS or dirpath not in with_logs or \
                _inside(dirpath, claimed) or not check_name_ok(name):
            continue
        if any(os.path.join(dirpath, c) in with_logs for c in children & LOG_LAYOUT_MARKERS):
            guess(dirpath, "log layout")
    for dirpath, children, depth, kinds in dir_records:
        name = os.path.basename(dirpath)
        if depth != 1 or "logs" not in kinds or name in STRUCTURAL_DIRS or dirpath not in with_logs \
                or _inside(dirpath, claimed) or not check_name_ok(name):
            continue
        if any(_under(c, dirpath) for c in claimed):
            continue
        guess(dirpath, "log directory")

    names_longest_first = sorted(profiles, key=len, reverse=True)
    unattributed = []
    for f in log_files:
        if any(_inside(f, p["log_dirs"]) for p in profiles.values()):
            continue
        base = os.path.basename(f)
        owner = next((n for n in names_longest_first if base.startswith(n) and len(base) > len(n)
                      and base[len(n)] in "_.-"), None)
        if owner:
            profiles[owner]["log_files"].append(f)
        else:
            unattributed.append(f)

    for name, p in profiles.items():
        p["dirs"] = _topmost(named_dirs.get(name, []))
        for kind, files in (("sockets", sockets), ("pid_files", pids)):
            for f in files:
                parts = f.split(os.sep)
                if _inside(f, p["dirs"]) or name in parts or os.path.basename(f).startswith(name + "_"):
                    p[kind].append(f)
        socks = sorted(p["sockets"], key=lambda s: os.path.basename(s) != "service_profile_status.sock")
        p["status_socket"] = socks[0] if socks else None

    return {
        "profiles": profiles,
        "transaction_dirs": sorted(set(transactions)),
        "unattributed_logs": unattributed,
        "special_files": special,
        "sockets": sockets,
        "truncated": budget["truncated"],
        "visited": CONFIG.max_index_files - budget["left"],
        "seconds": round(time.time() - started, 3),
        "built": time.time(),
    }


def check_name_ok(name):
    return bool(re.match(r"^[A-Za-z0-9_.@-]{1,128}$", name)) and not name.startswith(".")


def get_index(refresh=False):
    with _index_lock:
        now = time.time()
        if refresh or _index_cache["data"] is None or now - _index_cache["time"] > INDEX_TTL:
            _index_cache["data"] = build_index()
            _index_cache["time"] = now
        return _index_cache["data"]


def discover_profiles():
    return get_index()["profiles"]


def profile_dirs(profile):
    check_profile_name(profile)
    profiles = discover_profiles()
    if profile not in profiles:
        profiles = get_index(refresh=True)["profiles"]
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
    candidates = list(info.get("config_files", []))
    for d in info.get("dirs", []):
        for path in walk_files(d, max_depth=2, max_files=2000):
            if os.path.splitext(os.path.basename(path))[0] == profile and \
                    path.lower().endswith((".yml", ".yaml")):
                candidates.append(path)

    def score(path):
        base = os.path.splitext(os.path.basename(path))[0]
        s = 0
        if base == profile:
            s -= 10
        if base in ("config", "profile", "main"):
            s -= 3
        if os.sep + "backup" + os.sep in path or os.sep + "restored" + os.sep in path:
            s += 20
        try:
            with open(path, "rb") as f:
                head = decode(f.read(16384))
            if re.search(r"(?m)^service:", head):
                s -= 5
            if re.search(r"(?m)^profile:", head):
                s -= 2
            mtime = -os.stat(path).st_mtime
        except OSError:
            s += 100
            mtime = 0
        return (s, mtime, path)

    seen = []
    for c in candidates:
        if c not in seen and not is_denied_name(c):
            seen.append(c)
    return sorted(seen, key=score)


def is_transaction_path(path):
    """EVH stage files and ModSecurity Concurrent audit files: one file per request."""
    parts = path.split(os.sep)
    for part in parts[:-1]:
        if _is_transaction_dir_name(part):
            return True
    return False


def walk_log_dir(top, max_depth=None):
    """Like walk_files, but skips per-request transaction directories."""
    if max_depth is None:
        max_depth = CONFIG.max_depth
    top_depth = top.rstrip(os.sep).count(os.sep)
    for dirpath, dirnames, filenames in os.walk(top, followlinks=False):
        if dirpath.count(os.sep) - top_depth >= max_depth:
            dirnames[:] = []
        dirnames[:] = sorted(d for d in dirnames if not _is_transaction_dir_name(d)
                             and d.lower() not in DENY_DIR_NAMES)
        if len(filenames) > TRANSACTION_DIR_FILES:
            continue
        for fn in sorted(filenames):
            yield os.path.join(dirpath, fn)


def profile_log_files(profile, include_rotated=True):
    info = profile_dirs(profile)
    files = []
    for d in info.get("log_dirs", []):
        for path in walk_log_dir(d):
            name = os.path.basename(path)
            if not LOG_FILE_RE.search(name):
                continue
            if not include_rotated and not name.endswith((".log", ".debug")):
                continue
            files.append(path)
    for path in info.get("log_files", []):
        if path not in files and (include_rotated or path.endswith((".log", ".debug"))):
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
    if isinstance(prof, str) and check_name_ok(prof):
        for d in discover_profiles().get(prof, {}).get("dirs", []):
            if d not in base_dirs:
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
        sock_path = profile_dirs(profile).get("status_socket")
        if not sock_path:
            raise ToolError("no unix socket found for profile %r; pass 'port' of its status "
                            "service instead" % profile)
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
    """profiles.yml / settings.yml of the configurator, wherever they are."""
    found = list(get_index()["special_files"])
    root = os.path.join(CONFIG.install_root, "sowa-config")
    if os.path.isdir(root):
        for path in walk_files(root, max_depth=4, max_files=5000):
            if os.path.basename(path) in ("profiles.yml", "settings.yml") and path not in found:
                found.append(path)
    return found[:10]


def _file_line(path, width=60):
    try:
        st = os.stat(path)
        return "  %-*s %10s  %s" % (width, path, fmt_size(st.st_size), fmt_time(st.st_mtime))
    except OSError as e:
        return "  %-*s %s" % (width, path, e)


def tool_sowa_overview(args):
    idx = get_index(refresh=bool(args.get("refresh")))
    lines = ["SOWA read-only debug server %s" % SERVER_VERSION, ""]
    lines.append("Allowed roots (all indexed the same way, at any depth):")
    for r, kinds in CONFIG.root_kinds.items():
        lines.append("  %-40s %-14s %s" % (r, ",".join(kinds),
                                           "exists" if os.path.isdir(r) else "missing"))
    lines.append("")
    lines.append("Index: %d entries visited in %ss%s (max depth %d)" % (
        idx["visited"], idx["seconds"],
        ", TRUNCATED - raise --max-index-files" if idx["truncated"] else "", CONFIG.max_depth))
    lines.append("")
    profiles = idx["profiles"]
    lines.append("Profiles (%d):" % len(profiles))
    for name, p in profiles.items():
        flags = ["found by " + "+".join(p["found_by"])]
        flags.append("%d config" % len(p["config_files"]))
        if p["log_dirs"] or p["log_files"]:
            flags.append("logs: %s" % ", ".join((p["log_dirs"] + p["log_files"])[:3]))
        if p["status_socket"]:
            flags.append("status.sock")
        if p["pid_files"]:
            flags.append("pid: %s" % ", ".join(os.path.basename(x) for x in p["pid_files"][:5]))
        lines.append("  %-32s %s" % (name, "; ".join(flags)))
    tx = idx["transaction_dirs"]
    if tx:
        lines.append("")
        lines.append("Per-request directories (EVH stages, ModSecurity audit; use find_request): %d"
                     % len(tx))
        for d in tx[:10]:
            lines.append("  " + d)
    other = sorted(idx["unattributed_logs"], key=lambda f: f.count(os.sep))
    if other:
        lines.append("")
        lines.append("Logs not tied to a profile (e.g. sowa-config.log, sowa-nginx.log, sowa-mds.log):")
        for f in other[:40]:
            lines.append(_file_line(f))
        if len(other) > 40:
            lines.append("  ... %d more" % (len(other) - 40))
    for sp in find_registry_files():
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
    for root in (CONFIG.install_root,):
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
    profiles = get_index(refresh=bool(args.get("refresh")))["profiles"]
    if not profiles:
        return ("No profiles found. Searched YAML with top-level 'profile:', */system/sowa.conf "
                "and log directories under %s." % ", ".join(CONFIG.roots))
    return json.dumps(list(profiles.values()), ensure_ascii=False, indent=2)


def tool_profile_info(args):
    profile = check_profile_name(args["profile"])
    info = profile_dirs(profile)
    idx = get_index()
    out = collections.OrderedDict()
    out["profile"] = profile
    out["found_by"] = info["found_by"]
    out["dirs"] = info["dirs"]
    out["log_dirs"] = info["log_dirs"]
    out["status_socket"] = info["status_socket"]
    if info["sockets"]:
        out["sockets"] = info["sockets"]
    pids = collections.OrderedDict()
    for path in info["pid_files"]:
        try:
            with open(path, "rb") as f:
                pid = decode(f.read(32)).strip()
            alive = pid.isdigit() and os.path.exists("/proc/%s" % pid)
            pids[path] = "%s (%s)" % (pid, "running" if alive else "not running")
        except OSError as e:
            pids[path] = str(e)
    if pids:
        out["pid_files"] = pids
    configs = find_profile_configs(profile)
    out["config_files"] = configs
    files = collections.OrderedDict()
    total = 0
    for d in info["dirs"]:
        if _inside(d, info["log_dirs"]):
            continue
        listed = []
        for path in walk_files(d, max_depth=6, max_files=3000):
            if is_transaction_path(path):
                continue
            total += 1
            if len(listed) < 300:
                listed.append(os.path.relpath(path, d) + (" [protected]" if is_denied_name(path) else ""))
        files[d] = listed
    if files:
        out["files_in_dirs"] = files
        if total > 300 * len(files):
            out["files_in_dirs_truncated"] = total
    evh = collections.OrderedDict()
    for d in idx["transaction_dirs"]:
        if _inside(d, info["log_dirs"]) or _inside(d, info["dirs"]):
            try:
                evh[d] = len(os.listdir(d))
            except OSError:
                evh[d] = None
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
    out["log_files"] = logs[:300]
    if len(logs) > 300:
        out["log_files_truncated"] = len(logs)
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
        out["note"] = ("No YAML with 'profile: %s' found under %s. If the source config lives "
                       "elsewhere, add that directory with --extra-root."
                       % (profile, ", ".join(CONFIG.roots)))
    return redact(json.dumps(out, ensure_ascii=False, indent=2, default=str))


def tool_get_profile_config(args):
    profile = check_profile_name(args["profile"])
    file_arg = args.get("file")
    configs = find_profile_configs(profile)
    if file_arg:
        real = resolve_path(file_arg if os.path.isabs(file_arg) else
                            os.path.join((profile_dirs(profile)["dirs"] or
                                          [os.path.dirname(c) for c in configs] or CONFIG.roots)[0],
                                         file_arg))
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
    if not args.get("path"):
        lines = ["Allowed roots (pass one of them as 'path'):"]
        for r in CONFIG.roots:
            if os.path.isdir(r):
                lines.append("  %s/  %d entries" % (r.rstrip(os.sep), len(_listdir(r))))
            else:
                lines.append("  %s  (missing)" % r)
        return "\n".join(lines)
    real = resolve_path(args["path"])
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
    if args.get("root"):
        tops = [resolve_path(args["root"])]
        if not os.path.isdir(tops[0]):
            raise ToolError("%s is not a directory" % tops[0])
    else:
        tops = [r for r in CONFIG.roots if os.path.isdir(r)]
    root = ", ".join(tops)
    name_glob = args.get("name", "*")
    contains = compile_regex(args.get("contains"), True)
    max_results = int(args.get("max_results", 200))
    newer = args.get("modified_within_minutes")
    cutoff = time.time() - float(newer) * 60 if newer is not None else None
    results = []
    scanned = 0
    def all_files():
        for top in tops:
            for path in walk_files(top, max_depth=int(args.get("max_depth", 10)), max_files=200000):
                yield path

    for path in all_files():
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
        info = profile_dirs(args["profile"])
        tops = info["log_dirs"] + [d for d in info["dirs"] if not _inside(d, info["log_dirs"])]
    else:
        tops = [r for r in CONFIG.roots if os.path.isdir(r)]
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
    tx_files = sorted(set(tx_files))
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
        seen = set()
        for top in tops:
            for path in walk_log_dir(top):
                if path in seen or not path.endswith((".log", ".debug")) or is_denied_name(path):
                    continue
                seen.add(path)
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
P_REFRESH = {"type": "boolean", "default": False,
             "description": "rebuild the file index now (it is cached for 30 s)"}
P_PATH = {"type": "string", "description": "Absolute path, or relative to an allowed root",
          "maxLength": 4096}

TOOLS = [
    {
        "name": "sowa_overview",
        "title": "SOWA overview",
        "description": "Overview of the SOWA host: allowed roots (all SOWA directories), profiles "
                       "discovered at any depth in any of them (by 'profile:' in YAML, "
                       "system/sowa.conf and log directories), "
                       "logs not tied to a profile (sowa-config.log etc.), per-request directories "
                       "and version files. Start here.",
        "inputSchema": _obj({"refresh": P_REFRESH}),
        "handler": tool_sowa_overview,
    },
    {
        "name": "list_profiles",
        "title": "List profiles",
        "description": "List SOWA profiles with how each was found, its config files, directories, "
                       "log directories, sockets and pid files. Nothing is assumed about nesting: "
                       "configs are YAML files with a top-level 'profile: <name>', log directories "
                       "are directories named like the profile at any depth.",
        "inputSchema": _obj({"refresh": P_REFRESH}),
        "handler": tool_list_profiles,
    },
    {
        "name": "profile_info",
        "title": "Profile details",
        "description": "Everything about one profile: its directories and files, config files, "
                       "log files, EVH transaction dirs, pid files, "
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
        "description": "List a directory inside the allowed roots with type, size, mtime and mode. "
                       "Without 'path' lists the allowed roots.",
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
        "description": "Find files by name glob under an allowed root (default: all roots), "
                       "optionally by content regex or modification time.",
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
    "EVH and ModSecurity records. Profiles, configs and logs are discovered at any depth in "
    "every SOWA directory; paths differ per profile, so take them from profile_info "
    "instead of guessing. No tool can change anything."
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

    def handle_error(self, request, client_address):
        log("%s: connection error: %s" % (client_address[0], sys.exc_info()[1]))


def make_tls_context(cert_file, key_file):
    import ssl
    proto = getattr(ssl, "PROTOCOL_TLS_SERVER", None) or ssl.PROTOCOL_SSLv23
    ctx = ssl.SSLContext(proto)
    if hasattr(ctx, "minimum_version"):
        ctx.minimum_version = ssl.TLSVersion.TLSv1_2  # novermin (3.7+, guarded)
    else:
        for opt in ("OP_NO_SSLv2", "OP_NO_SSLv3", "OP_NO_TLSv1", "OP_NO_TLSv1_1"):
            ctx.options |= getattr(ssl, opt, 0)
    ctx.options |= getattr(ssl, "OP_NO_COMPRESSION", 0)
    ctx.load_cert_chain(cert_file, key_file)
    return ctx


def make_handler(path, token, allowed_origins):
    class Handler(BaseHTTPRequestHandler):
        server_version = "%s/%s" % (SERVER_NAME, SERVER_VERSION)
        sys_version = ""
        protocol_version = "HTTP/1.1"
        timeout = 60

        def setup(self):
            # TLS handshake runs here, in the worker thread, so a slow client cannot block accept().
            self.request.settimeout(self.timeout)
            if hasattr(self.request, "do_handshake"):
                self.request.do_handshake()
            BaseHTTPRequestHandler.setup(self)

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


def run_http(host, port, path, token, allowed_origins, tls_cert=None, tls_key=None):
    if host not in ("127.0.0.1", "localhost", "::1") and not token:
        log("WARNING: listening on %s without --token / SOWA_MCP_TOKEN; logs become readable "
            "by anyone who can reach this port" % host)
    httpd = ThreadingHTTPServer((host, port), make_handler(path, token, allowed_origins))
    scheme = "http"
    if tls_cert:
        ctx = make_tls_context(tls_cert, tls_key or tls_cert)
        httpd.socket = ctx.wrap_socket(httpd.socket, server_side=True, do_handshake_on_connect=False)
        scheme = "https"
    log("%s %s on %s://%s:%d%s, roots: %s" % (
        SERVER_NAME, SERVER_VERSION, scheme, host, port, path, ", ".join(CONFIG.roots)))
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

        # Arbitrary nesting: nothing here follows the documented layout.
        cfg = os.path.join(tmp, "home-sowacfg")
        deep = os.path.join(cfg, "team", "a", "deep", "proxies")
        os.makedirs(deep)
        with open(os.path.join(deep, "whatever.yaml"), "w") as f:
            f.write("# comment\nprofile: 'nested_prof'\nversion: 2.0.3\nservice:\n  service_http_proxy:\n"
                    "  - id: n1\n    listen:\n    - port: 7001\n    validators:\n      validator_json:\n"
                    "        request:\n        - method: post\n          schema: schemes/s.json\n")
        res = os.path.join(cfg, "resources", "x", "nested_prof", "schemes")
        os.makedirs(res)
        with open(os.path.join(res, "s.json"), "w") as f:
            f.write("{}\n")
        with open(os.path.join(cfg, "team", "notes.yml"), "w") as f:
            f.write("owner: team\n  profile: not_a_profile\n")
        nlog = os.path.join(logs, "env", "dc1", "nested_prof", "whatever")
        os.makedirs(nlog)
        with open(os.path.join(nlog, "app_error.log"), "w") as f:
            f.write("2026/12/10 07:00:00 [error] 1#1: nested upstream timed out\n")
        os.makedirs(os.path.join(nlog, "client_request"))
        with open(os.path.join(nlog, "client_request", "rq-77.log"), "w") as f:
            f.write("nested request body\n")
        ghost = os.path.join(logs, "env", "dc2", "ghost", "services")
        os.makedirs(ghost)
        with open(os.path.join(ghost, "g_error.log"), "w") as f:
            f.write("2026/12/10 07:00:00 [crit] 1#1: ghost failure\n")
        os.makedirs(os.path.join(logs, "flatprof"))
        with open(os.path.join(logs, "flatprof", "err.log"), "w") as f:
            f.write("2026/12/10 07:00:00 [error] 1#1: flat failure\n")
        with open(os.path.join(logs, "nested_prof-extra.log"), "w") as f:
            f.write("2026/12/10 07:00:00 [warn] 1#1: extra by name\n")

        with open(os.path.join(run, "json_validation", "debug.log"), "w") as f:
            f.write("2026/12/10 07:00:00 [debug] 1#1: runtime debug line\n")
        inst = os.path.join(tmp, "usr-local-sowa")
        os.makedirs(os.path.join(inst, "sowa-config"))
        with open(os.path.join(inst, "sowa-config", "sowa-config.log"), "w") as f:
            f.write("INFO configurator started\n")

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
            "--install-root", inst, "--extra-root", src,
            "--cfg-root", cfg, "--no-auto-roots"])
        CONFIG = Config(ns)
        _index_cache["data"] = None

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
        check("overview generated + global logs", "evh_profile" in t and "generated" in t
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
        r, s = call26("list_profiles", {"refresh": True})
        profs = dict((p["name"], p) for p in json.loads(text(r)))
        check("nested profile from config", "nested_prof" in profs
              and profs["nested_prof"]["config_files"] == [os.path.join(deep, "whatever.yaml")], text(r))
        check("nested profile logs by name", profs.get("nested_prof", {}).get("log_dirs") ==
              [os.path.join(logs, "env", "dc1", "nested_prof")], text(r))
        check("nested profile log by file name", os.path.join(logs, "nested_prof-extra.log") in
              profs.get("nested_prof", {}).get("log_files", []), text(r))
        check("guessed by log layout", "log layout" in profs.get("ghost", {}).get("found_by", []), text(r))
        check("guessed top-level log dir", "log directory" in profs.get("flatprof", {}).get("found_by", []),
              text(r))
        check("no false profiles", not set(profs) & {"env", "dc1", "dc2", "not_a_profile", "whatever",
                                                     "services", "team"}, str(sorted(profs)))
        r, s = call26("profile_info", {"profile": "nested_prof"})
        t = text(r)
        check("nested profile_info", "7001" in t and "app_error.log" in t and "rq-77" not in t
              and "schemes/s.json" in t and "not found" not in t, t)
        r, s = call26("log_error_summary", {"profile": "nested_prof"})
        check("nested error summary", "nested upstream timed out" in text(r)
              and "extra by name" in text(r), text(r))
        r, s = call26("find_request", {"request_id": "rq-77"})
        check("nested find_request", "nested request body" in text(r), text(r))
        r, s = call26("list_profiles", {"refresh": True})
        profs = dict((p["name"], p) for p in json.loads(text(r)))
        check("logs outside logs roots", os.path.join(run, "json_validation", "debug.log") in
              [f for f in walk_log_dir(run)] and any(_under(os.path.join(run, "json_validation", "debug.log"), d)
                                                    for d in profs["json_validation"]["log_dirs"]), text(r))
        r, s = call26("sowa_overview", {})
        check("unattributed log in any root", os.path.join(inst, "sowa-config", "sowa-config.log") in text(r),
              text(r))
        check("root kinds", guess_root_kind("/sowalogs") == "logs"
              and guess_root_kind("/sowarun") == "run" and guess_root_kind("/sowacfg") == "cfg"
              and guess_root_kind("/sowa") == "sowa", "")
        r, s = call26("search_logs", {"profile": "ghost", "pattern": "ghost failure"})
        check("guessed profile search", "1 match" in text(r), text(r))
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
    p.add_argument("--tls-cert", default=env("SOWA_MCP_TLS_CERT"),
                   help="serve HTTPS with this PEM certificate (chain); env SOWA_MCP_TLS_CERT")
    p.add_argument("--tls-key", default=env("SOWA_MCP_TLS_KEY"),
                   help="PEM private key for --tls-cert (if not inside the cert file); env SOWA_MCP_TLS_KEY")
    p.add_argument("--allow-origin", action="append", default=[],
                   help="allowed browser Origin (repeatable); requests with other Origin get 403")
    p.add_argument("--cfg-root", action="append", default=_split_paths(env("SOWA_CFG_ROOTS")),
                   help="where profile YAML/resources live, searched at any depth (repeatable; "
                        "default: home of user sowacfg, /sowacfg)")
    p.add_argument("--logs-root", action="append", default=_split_paths(env("SOWA_LOGS_ROOTS")),
                   help="where logs live, searched at any depth (repeatable; default /sowalogs)")
    p.add_argument("--sowa-root", default=env("SOWA_ROOT", "/sowa"),
                   help="generated profiles, also searched for profile configs")
    p.add_argument("--run-root", default=env("SOWA_RUN_ROOT", "/sowarun"),
                   help="pid files and status sockets")
    p.add_argument("--install-root", default=env("SOWA_INSTALL_ROOT", "/usr/local/sowa"))
    p.add_argument("--extra-root", action="append", default=_split_paths(env("SOWA_MCP_EXTRA_ROOTS")),
                   help="additional readable directory searched for profiles (repeatable)")
    p.add_argument("--no-auto-roots", action="store_true",
                   help="do not add %s automatically" % ", ".join(AUTO_ROOT_GLOBS))
    p.add_argument("--max-depth", type=int, default=int(env("SOWA_MCP_MAX_DEPTH", "16")),
                   help="max directory depth when indexing roots")
    p.add_argument("--max-index-files", type=int, default=300000,
                   help="max files visited per index rebuild")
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
        if args.tls_key and not args.tls_cert:
            build_parser().error("--tls-key requires --tls-cert")
        run_http(args.host, args.port, args.path, args.token, set(args.allow_origin),
                 args.tls_cert, args.tls_key)
    else:
        run_stdio()
    return 0


if __name__ == "__main__":
    sys.exit(main())
