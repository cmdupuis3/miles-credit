"""Generate `src/api/types.gen.ts` from credit-mcp's Pydantic models, so the GUI and the API can't drift silently.

Run it with a Python that can import credit_mcp (its own venv works):

    ../credit-mcp/.venv/bin/python scripts/gen_types.py          # write src/api/types.gen.ts
    ../credit-mcp/.venv/bin/python scripts/gen_types.py --check  # exit 1 if the file is out of date

Response models (`credit_mcp.models`) are generated from their *serialization* schema: every field is present in a
response, and floats may arrive as "NaN" / "Infinity" / "-Infinity" (CONTRACTS A1.15), so float fields are typed
`Float`. Request bodies (the `*Request` models in `credit_mcp.faces.http_app`) use the *validation* schema, where
fields with defaults are optional.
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

HERE = Path(__file__).resolve().parent
OUT = HERE.parent / "src" / "api" / "types.gen.ts"

REQUEST_MODELS = [
    "ApprovalRequest", "DecideRequest", "StartRequest", "PlanRequest", "CancelRequest", "ResumeRequest", "SyncRequest",
    "AdoptRequest", "CheckRequest", "EditRequest", "WriteRequest", "CreateConfigRequest", "CopyTemplateRequest",
    "ConvertRequest", "RenderRequest", "ActivityRequest", "FocusRequest", "ShowRequest", "GuideRequest", "GuidePopRequest",
]
ALIASES = ["RunKind", "RunState", "JobStateName", "HealthFlag", "Severity", "ConnectionState"]


def ts_literal(v: Any) -> str:
    return json.dumps(v)


class Gen:
    def __init__(self, response: bool):
        self.response = response  # serialization schema: floats may be strings, all fields present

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
            return "Float" if self.response else "number"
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
            opt = "" if (self.response or name in req) else "?"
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
            opt = "" if (self.response or prop in req) else "?"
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
                   if inspect.isclass(v) and issubclass(v, m._Model) and v is not m._Model]
    req_models = [getattr(h, n) for n in REQUEST_MODELS]

    out = [
        "// Generated by scripts/gen_types.py from credit_mcp.models and credit_mcp.faces.http_app. Do not edit.",
        "// Regenerate: ../credit-mcp/.venv/bin/python scripts/gen_types.py",
        "",
        "/** A float in a response: NaN and infinities arrive as strings (CONTRACTS A1.15). Read it with `toNum`. */",
        'export type Float = number | "NaN" | "Infinity" | "-Infinity";',
        "",
    ]
    for alias in ALIASES:
        args = typing.get_args(getattr(m, alias))
        out.append(f"export type {alias} = {' | '.join(ts_literal(a) for a in args)};")
    out.append("")
    out.append("/** What a guide step can point at without a parameter; the GUI marks each with data-guide (Amendment 11). */")
    out.append(f"export const GUIDE_FIXED_TARGETS = {json.dumps(list(m.GUIDE_FIXED_TARGETS))} as const;")
    out.append(f"export const GUIDE_MAX_STEPS = {m.GUIDE_MAX_STEPS};")
    out.append("")

    resp = collect(resp_models, "serialization")
    g = Gen(response=True)
    for name in sorted(resp):
        schema, doc = resp[name]
        out.append(g.interface(name, schema, doc))
        out.append("")

    req = collect(req_models, "validation")
    g = Gen(response=False)
    for name in REQUEST_MODELS:
        schema, doc = req[name]
        out.append(g.interface(name, schema, doc))
        out.append("")
    for name in sorted(set(req) - set(REQUEST_MODELS) - set(resp)):
        schema, doc = req[name]
        out.append(g.interface(name, schema, doc))
        out.append("")
    return "\n".join(out).rstrip() + "\n"


def main() -> int:
    p = argparse.ArgumentParser()
    p.add_argument("--check", action="store_true", help="fail if the generated file is out of date")
    args = p.parse_args()
    text = generate()
    if args.check:
        if not OUT.exists() or OUT.read_text() != text:
            print(f"{OUT} is out of date: run scripts/gen_types.py", file=sys.stderr)
            return 1
        return 0
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(text)
    print(f"wrote {OUT}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
