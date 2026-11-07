"""Comment-preserving YAML edits on dotted paths (ruamel.yaml round-trip).

Paths: ``trainer.num_epoch``, ``data.source.ERA5.levels``, list indices as ``a.b.0`` or ``a.b[0]``. A key that itself
contains a dot can be escaped: ``a.some\\.key``.

Ops:
- ``set``: create intermediate mappings as needed; index == len(list) appends.
- ``delete``: the path must exist.
- ``merge``: a mapping value deep-merges into the mapping at the path (created if missing); a list value extends the
  sequence at the path.

A value that replaces a flow-style collection (``levels: [10, 50]``, ``{a: 1}``) is written in flow style too, so an
edit changes the values and not the layout. A whole number replacing a float stays a float (JSON can't say ``2.0``, and
``grad_max_norm: 2`` would change the type). Setting an anchored value (``epochs: &epochs 3``) keeps the anchor, and
every alias of it (``total: *epochs``) follows the new value.
"""

from __future__ import annotations

import difflib
import io
import math
from typing import Any

from ruamel.yaml import YAML
from ruamel.yaml.comments import CommentedMap, CommentedSeq
from ruamel.yaml.scalarbool import ScalarBoolean
from ruamel.yaml.scalarint import ScalarInt
from ruamel.yaml.scalarstring import PlainScalarString
from ruamel.yaml.util import load_yaml_guess_indent

from ..models import EditOp
from ..service_api import ServiceError


def parse_path(path: str) -> list[str | int]:
    if not path or not path.strip():
        raise ServiceError("bad_request", "empty config path")
    parts: list[str] = []
    cur = ""
    i = 0
    while i < len(path):
        ch = path[i]
        if ch == "\\" and i + 1 < len(path):
            cur += path[i + 1]
            i += 2
            continue
        if ch == ".":
            parts.append(cur)
            cur = ""
        elif ch == "[":
            j = path.index("]", i)
            if cur:
                parts.append(cur)
            parts.append(path[i : j + 1])
            cur = ""
            i = j + 1
            if i < len(path) and path[i] == ".":
                i += 1
            continue
        else:
            cur += ch
        i += 1
    if cur:
        parts.append(cur)
    out: list[str | int] = []
    for p in parts:
        if p.startswith("[") and p.endswith("]"):
            out.append(int(p[1:-1]))
        elif p.lstrip("-").isdigit():
            out.append(int(p))
        elif p == "":
            raise ServiceError("bad_request", f"bad config path {path!r}")
        else:
            out.append(p)
    return out


def _yaml(text: str) -> tuple[YAML, Any]:
    y = YAML(typ="rt")
    y.preserve_quotes = True
    y.width = 4096
    try:
        data, indent, block_seq_indent = load_yaml_guess_indent(text) if text.strip() else (None, 2, 0)
    except Exception as e:
        raise ServiceError("config_error", f"cannot parse YAML: {e}") from e
    bsi = block_seq_indent or 0
    seq_indent = indent or 2
    y.indent(mapping=_guess_mapping_indent(text), sequence=max(seq_indent, bsi + 2), offset=bsi)
    try:
        data = y.load(text) if text.strip() else CommentedMap()
    except Exception as e:
        raise ServiceError("config_error", f"cannot parse YAML: {e}") from e
    if data is None:
        data = CommentedMap()
    return y, data


def _guess_mapping_indent(text: str) -> int:
    """Indent step of nested mappings (ruamel's guess reports the sequence indent)."""
    prev: tuple[int, bool] | None = None
    for raw in text.splitlines():
        stripped = raw.split(" #", 1)[0].rstrip()
        if not stripped.strip() or stripped.lstrip().startswith("#"):
            continue
        ind = len(stripped) - len(stripped.lstrip())
        body = stripped.strip()
        if prev is not None and prev[1] and not body.startswith("-") and ind > prev[0]:
            return ind - prev[0]
        prev = (ind, body.endswith(":") and not body.startswith("-"))
    return 2


def _to_node(value: Any) -> Any:
    if isinstance(value, dict):
        m = CommentedMap()
        for k, v in value.items():
            m[k] = _to_node(v)
        return m
    if isinstance(value, list):
        s = CommentedSeq()
        for v in value:
            s.append(_to_node(v))
        return s
    return value


def _keep_style(old: Any, new: Any) -> Any:
    """Give `new` the style of what it replaces: a flow collection stays flow (`[a, b]` must not come back as a block
    list), and a whole number replacing a float stays a float."""
    if isinstance(old, float) and isinstance(new, int) and not isinstance(new, bool):
        return float(new)
    if isinstance(old, CommentedSeq) and isinstance(new, CommentedSeq) and old.fa.flow_style():
        new.fa.set_flow_style()
    elif isinstance(old, CommentedMap) and isinstance(new, CommentedMap) and old.fa.flow_style():
        new.fa.set_flow_style()
    return new


def _anchor_name(node: Any) -> str | None:
    anchor = getattr(node, "anchor", None)
    return getattr(anchor, "value", None) if anchor is not None else None


def _anchored(value: Any, name: str) -> Any:
    """`value` as a node carrying the anchor `name` (None can't carry one)."""
    if isinstance(value, (CommentedMap, CommentedSeq)):
        value.yaml_set_anchor(name, always_dump=True)
        return value
    if isinstance(value, bool):
        return ScalarBoolean(value, anchor=name)
    if isinstance(value, int):
        return ScalarInt(value, anchor=name)
    if isinstance(value, float) and math.isfinite(value):
        return YAML(typ="rt").load(f"&{name} {value!r}")  # a ScalarFloat needs its text layout, so parse it
    if isinstance(value, str):
        return PlainScalarString(value, anchor=name)
    return value


def _replace_everywhere(root: Any, old: Any, new: Any) -> None:
    """Put `new` wherever `old` is: its anchor and each alias of it."""
    stack, seen = [root], set()
    while stack:
        node = stack.pop()
        if id(node) in seen:
            continue
        seen.add(id(node))
        slots = list(node.keys()) if isinstance(node, dict) else range(len(node)) if isinstance(node, list) else []
        for k in slots:
            v = node[k]
            if v is old:
                node[k] = new
            elif isinstance(v, (dict, list)):
                stack.append(v)


def _existing(node: Any, key: str | int) -> Any:
    if isinstance(key, int):
        return node[key] if isinstance(node, list) and -len(node) <= key < len(node) else None
    return node.get(key) if isinstance(node, dict) else None


def _child(node: Any, key: str | int, path: str, create: bool) -> Any:
    if isinstance(key, int):
        if not isinstance(node, list):
            raise ServiceError("bad_request", f"{path}: index {key} into a non-list")
        if -len(node) <= key < len(node):
            return node[key]
        raise ServiceError("bad_request", f"{path}: index {key} out of range (length {len(node)})")
    if not isinstance(node, dict):
        raise ServiceError("bad_request", f"{path}: {key!r} is under a non-mapping")
    if key not in node:
        if not create:
            raise ServiceError("bad_request", f"{path}: no key {key!r}")
        node[key] = CommentedMap()
    return node[key]


def _assign(node: Any, key: str | int, value: Any, path: str) -> None:
    if isinstance(key, int):
        if not isinstance(node, list):
            raise ServiceError("bad_request", f"{path}: index {key} into a non-list")
        if key == len(node):
            node.append(value)
        elif -len(node) <= key < len(node):
            node[key] = _keep_style(node[key], value)
        else:
            raise ServiceError("bad_request", f"{path}: index {key} out of range (length {len(node)})")
        return
    if not isinstance(node, dict):
        raise ServiceError("bad_request", f"{path}: {key!r} is under a non-mapping")
    node[key] = _keep_style(node.get(key), value)


def _deep_merge(dst: Any, src: dict[str, Any]) -> None:
    for k, v in src.items():
        if isinstance(v, dict) and isinstance(dst.get(k), dict):
            _deep_merge(dst[k], v)
        else:
            dst[k] = _keep_style(dst.get(k), _to_node(v))


def apply_op(root: Any, op: EditOp) -> None:
    keys = parse_path(op.path)
    parent = root
    for k in keys[:-1]:
        parent = _child(parent, k, op.path, create=op.op != "delete")
    last = keys[-1]
    if op.op == "set":
        old = _existing(parent, last)
        new = _keep_style(old, _to_node(op.value))
        name = _anchor_name(old)
        if name and new is not None:
            _replace_everywhere(root, old, _anchored(new, name))
        else:
            _assign(parent, last, new, op.path)
    elif op.op == "delete":
        _child(parent, last, op.path, create=False)  # must exist
        del parent[last]
    elif op.op == "merge":
        if isinstance(op.value, dict):
            target = _child(parent, last, op.path, create=True)
            if not isinstance(target, dict):
                raise ServiceError("bad_request", f"{op.path}: merge of a mapping into a non-mapping")
            _deep_merge(target, op.value)
        elif isinstance(op.value, list):
            if isinstance(last, str) and isinstance(parent, dict) and last not in parent:
                parent[last] = CommentedSeq()
            target = _child(parent, last, op.path, create=False)
            if not isinstance(target, list):
                raise ServiceError("bad_request", f"{op.path}: merge of a list into a non-list")
            target.extend(_to_node(v) for v in op.value)
        else:
            raise ServiceError("bad_request", f"{op.path}: merge needs a mapping or list value")
    else:  # pragma: no cover - pydantic restricts op
        raise ServiceError("bad_request", f"unknown op {op.op!r}")


def apply_ops(text: str, ops: list[EditOp]) -> str:
    y, data = _yaml(text)
    for op in ops:
        apply_op(data, op)
    buf = io.StringIO()
    y.dump(data, buf)
    return buf.getvalue()


def unified_diff(old: str, new: str, path: str) -> str:
    return "".join(
        difflib.unified_diff(
            old.splitlines(keepends=True), new.splitlines(keepends=True), fromfile=f"a{path}", tofile=f"b{path}"
        )
    )
