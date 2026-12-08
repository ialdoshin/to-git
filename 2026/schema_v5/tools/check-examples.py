#!/usr/bin/env python3
"""Прогоняет examples/*/{valid,invalid} через RapidJSON и python-jsonschema (Draft4).

pip install python-rapidjson jsonschema
python3 tools/check-examples.py
"""

import json
import pathlib
import sys

import jsonschema
import rapidjson

ROOT = pathlib.Path(__file__).resolve().parent.parent
SCHEMAS = {
    "request": "mcp-request.json",
    "response": "mcp-response.json",
    "sse": "mcp-response-sse.json",
}


def rapidjson_check(validator, text):
    try:
        validator(text)
        return True, ""
    except rapidjson.ValidationError as e:
        keyword, schema_path, doc_path = e.args
        return False, f"{keyword} {doc_path}"


def main():
    failed = 0
    for kind, schema_file in SCHEMAS.items():
        schema_text = (ROOT / schema_file).read_text(encoding="utf-8")
        rj = rapidjson.Validator(schema_text)
        js = jsonschema.Draft4Validator(json.loads(schema_text))
        for expected in ("valid", "invalid"):
            for path in sorted((ROOT / "examples" / kind / expected).glob("*.json")):
                text = path.read_text(encoding="utf-8")
                rj_ok, rj_why = rapidjson_check(rj, text)
                js_ok = js.is_valid(json.loads(text))
                want = expected == "valid"
                good = rj_ok == want and js_ok == want
                failed += not good
                mark = "ok  " if good else "FAIL"
                verdict = "проходит" if rj_ok else f"отклонён ({rj_why})"
                extra = "" if rj_ok == js_ok else f"; jsonschema: {'проходит' if js_ok else 'отклонён'}"
                print(f"{mark} {kind}/{expected}/{path.name}: {verdict}{extra}")
    print("все примеры дают ожидаемый результат" if not failed else f"{failed} примеров с неожиданным результатом")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
