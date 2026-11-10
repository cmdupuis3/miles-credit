"""Generate credit-gui's `src/api/types.gen.ts` from credit-mcp's Pydantic models, so the GUI and the API can't drift
silently. `tests/test_gen_ts.py` fails when the GUI's copy is out of date.

    .venv/bin/python scripts/gen_ts.py          # write ../credit-gui/src/api/types.gen.ts
    .venv/bin/python scripts/gen_ts.py --check  # exit 1 if it is out of date
    .venv/bin/python scripts/gen_ts.py --out PATH

Response models (`credit_mcp.models`) are generated from their *serialization* schema: every field is present in a
response, and floats may arrive as "NaN" / "Infinity" / "-Infinity" (CONTRACTS "Conventions"), so float fields are
typed `Float`. The `_Sparse` models describe plain dicts whose keys may be absent: fields with defaults are optional and
floats are plain numbers. Request bodies (the `*Request` models in `credit_mcp.faces.http_app`) use the *validation*
schema, where fields with defaults are optional.
"""

from __future__ import annotations

import argparse
import inspect
import json
import sys
import typing
from pathlib import Path
from typing import Any

from pydantic import BaseModel

OUT = Path(__file__).resolve().parents[2] / "credit-gui" / "src" / "api" / "types.gen.ts"

ALIASES = ["RunKind", "RunState", "JobStateName", "HealthFlag", "Severity", "ConnectionState", "ApprovalAction",
           "ApprovalState", "StageKey", "StageStatus"]


def ts_literal(v: Any) -> str:
    return json.dumps(v)


class Gen:
    def __init__(self, response: bool, sparse: bool = False):
        self.response = response  # serialization schema: floats may be strings, all fields present
        self.sparse = sparse  # a plain dict: fields with defaults may be absent, floats are plain numbers

    @property
    def all_present(self) -> bool:
        return self.response and not self.sparse

    def type_of(self, s: dict[str, Any]) -> str:
        if not s:
            return "unknown"
        if "$ref" in s:
            return s["$ref"].rsplit("/", 1)[-1]
        if "anyOf" in s:
            parts = [self.type_of(x) for x in s["anyOf"]]
            return " | ".join(dict.fromkeys(parts))
        if "allOf" in s and len(s["allOf"]) == 1:
            return self.type_of(s["allOf"][0])
        if "const" in s:
            return ts_literal(s["const"])
        if "enum" in s:
            return " | ".join(ts_literal(v) for v in s["enum"])
        t = s.get("type")
        if isinstance(t, list):
            return " | ".join(self.type_of({**s, "type": x}) for x in t)
        if t == "null":
            return "null"
        if t == "string":
            return "string"
        if t == "integer":
            return "number"
        if t == "number":
            return "Float" if self.response and not self.sparse else "number"
        if t == "boolean":
            return "boolean"
        if t == "array":
            inner = self.type_of(s.get("items") or {})
            return f"({inner})[]" if "|" in inner else f"{inner}[]"
        if t == "object":
            if s.get("properties"):
                return self.inline_object(s)
            ap = s.get("additionalProperties")
            if isinstance(ap, dict) and ap:
                return f"Record<string, {self.type_of(ap)}>"
            return "Record<string, unknown>"
        return "unknown"

    def inline_object(self, s: dict[str, Any]) -> str:
        req = set(s.get("required") or [])
        parts = []
        for name, p in s["properties"].items():
            opt = "" if (self.all_present or name in req) else "?"
            parts.append(f"{name}{opt}: {self.type_of(p)}")
        return "{ " + "; ".join(parts) + " }"

    def interface(self, name: str, s: dict[str, Any], doc: str | None) -> str:
        req = set(s.get("required") or [])
        lines = []
        if doc:
            lines.append(jsdoc(doc, ""))
        lines.append(f"export interface {name} {{")
        for prop, p in (s.get("properties") or {}).items():
            if p.get("description"):
                lines.append(jsdoc(p["description"], "  "))
            opt = "" if (self.all_present or prop in req) else "?"
            lines.append(f"  {prop}{opt}: {self.type_of(p)};")
        lines.append("}")
        return "\n".join(lines)


def jsdoc(text: str, indent: str) -> str:
    text = " ".join(text.split())
    return f"{indent}/** {text} */"


def model_doc(cls: type[BaseModel]) -> str | None:
    doc = inspect.getdoc(cls)
    if not doc or doc == inspect.getdoc(BaseModel):
        return None
    return doc.split("\n\n")[0]


def collect(models: list[type[BaseModel]], mode: str) -> dict[str, tuple[dict[str, Any], str | None]]:
    out: dict[str, tuple[dict[str, Any], str | None]] = {}
    for cls in models:
        schema = cls.model_json_schema(mode=mode, ref_template="#/$defs/{model}")
        for name, d in (schema.pop("$defs", None) or {}).items():
            out.setdefault(name, (d, None))
        out[cls.__name__] = (schema, model_doc(cls))
    return out


def generate() -> str:
    from credit_mcp import models as m
    from credit_mcp.faces import http_app as h

    resp_models = [v for v in vars(m).values()
                   if inspect.isclass(v) and issubclass(v, m._Model) and v not in (m._Model, m._Sparse)]
    sparse = {c.__name__ for c in resp_models if issubclass(c, m._Sparse)}
    request_names = [n for n, v in vars(h).items()
                     if n.endswith("Request") and inspect.isclass(v) and issubclass(v, BaseModel)]
    req_models = [getattr(h, n) for n in request_names]

    out = [
        "// Generated by credit-mcp/scripts/gen_ts.py from credit_mcp.models and credit_mcp.faces.http_app. Do not edit.",
        "// Regenerate: cd ../credit-mcp && .venv/bin/python scripts/gen_ts.py",
        "",
        '/** A float in a response: NaN and infinities arrive as strings (CONTRACTS "Conventions"). '
        'Read it with `toNum`. */',
        'export type Float = number | "NaN" | "Infinity" | "-Infinity";',
        "",
    ]
    for alias in ALIASES:
        args = typing.get_args(getattr(m, alias))
        out.append(f"export type {alias} = {' | '.join(ts_literal(a) for a in args)};")
    out.append("")
    out.append('/** What a guide step can point at without a parameter; the GUI marks each with data-guide '
               '(CONTRACTS "Guides"). */')
    out.append(f"export const GUIDE_FIXED_TARGETS = {json.dumps(list(m.GUIDE_FIXED_TARGETS))} as const;")
    out.append(f"export const GUIDE_MAX_STEPS = {m.GUIDE_MAX_STEPS};")
    out.append("")

    resp = collect(resp_models, "serialization")
    g, gs = Gen(response=True), Gen(response=True, sparse=True)
    for name in sorted(resp):
        schema, doc = resp[name]
        out.append((gs if name in sparse else g).interface(name, schema, doc))
        out.append("")

    req = collect(req_models, "validation")
    g = Gen(response=False)
    for name in request_names:
        schema, doc = req[name]
        out.append(g.interface(name, schema, doc))
        out.append("")
    for name in sorted(set(req) - set(request_names) - set(resp)):
        schema, doc = req[name]
        out.append(g.interface(name, schema, doc))
        out.append("")
    return "\n".join(out).rstrip() + "\n"


def main() -> int:
    p = argparse.ArgumentParser()
    p.add_argument("--check", action="store_true", help="fail if the generated file is out of date")
    p.add_argument("--out", type=Path, default=OUT, help=f"default: {OUT}")
    args = p.parse_args()
    out = args.out
    text = generate()
    if args.check:
        if not out.exists() or out.read_text() != text:
            print(f"{out} is out of date: run scripts/gen_ts.py", file=sys.stderr)
            return 1
        return 0
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(text)
    print(f"wrote {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
