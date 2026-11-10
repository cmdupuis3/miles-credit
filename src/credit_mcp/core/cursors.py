"""Public run cursors (remote-protocol.md "Cursors"; CONTRACTS "Sync and follow") and how core merges them.

Shape::

    {"run": {"mtime", "size"}, "events": {"<file>": off},
     "csv": {"rows", "size", "mtime", "header_sha", "first_row_sha"},
     "logs": {"<job_key>": {"path", "off", "size"}}}

Merging takes the max per key; ``csv`` and each ``logs`` entry merge as a unit, keeping the entry with the larger
``rows`` / ``off``. Merging lets overlapping sync and follow deliveries (or two processes) store cursors in any order
without going backwards.
"""

from __future__ import annotations

from typing import Any


def _n(v: Any) -> float:
    return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else -1.0


def merge_cursors(a: Any, b: Any) -> Any:
    if not isinstance(a, dict):
        return b
    if not isinstance(b, dict):
        return a
    out: dict[str, Any] = {}
    # run: max per key
    ra, rb = a.get("run"), b.get("run")
    if isinstance(ra, dict) and isinstance(rb, dict):
        out["run"] = {k: max(ra.get(k), rb.get(k), key=_n) for k in set(ra) | set(rb)}
    else:
        out["run"] = rb if isinstance(rb, dict) else ra
    # events: max per file
    ea, eb = a.get("events") or {}, b.get("events") or {}
    out["events"] = {f: max(ea.get(f), eb.get(f), key=_n) for f in set(ea) | set(eb)}
    # csv: entry with more rows (ties: b, the newer delivery)
    ca, cb = a.get("csv"), b.get("csv")
    if isinstance(ca, dict) and isinstance(cb, dict):
        out["csv"] = ca if _n(ca.get("rows")) > _n(cb.get("rows")) else cb
    else:
        out["csv"] = cb if cb is not None else ca
    # logs: per job, entry with the larger off; a different path means a new file: take b
    la, lb = a.get("logs") or {}, b.get("logs") or {}
    logs: dict[str, Any] = {}
    for k in set(la) | set(lb):
        x, y = la.get(k), lb.get(k)
        if not isinstance(x, dict):
            logs[k] = y
        elif not isinstance(y, dict):
            logs[k] = x
        elif x.get("path") != y.get("path"):
            logs[k] = y
        else:
            logs[k] = x if _n(x.get("off")) > _n(y.get("off")) else y
    out["logs"] = logs
    for k in set(a) | set(b):
        if k not in out:
            out[k] = b.get(k, a.get(k))
    return out
