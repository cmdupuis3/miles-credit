"""Parse CREDIT's tqdm frames from a scheduler log (the fallback for runs without proc events).

``BaseTrainer._log_batch_progress`` sets the description to::

    Epoch: N train_loss: x train_<metric>: y [train_std: z] lr: w

and tqdm renders ``{desc}: {pct}%|{bar}| {n}/{total} [{elapsed}<{remaining}, {rate}it/s{postfix}]``. Validation
bars use ``valid_`` keys and no ``lr``. Everything is optional: frames may be cut off, carry ANSI codes, use
``s/it``, ``?`` placeholders, ``nan``/``inf`` values, or have no total (``1200it [12:34, 1.59it/s]``).
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass, field
from typing import Any

from .timeutil import parse_hms

_ANSI = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")
_NUM = r"[-+]?(?:\d+(?:\.\d*)?(?:[eE][-+]?\d+)?|\.\d+(?:[eE][-+]?\d+)?|nan|NaN|NAN|inf|Inf|INF|-inf|-Inf)"
_PAIR = re.compile(r"(?<![\w/.\-])([A-Za-z_][\w/.\-]*)\s*:\s+(" + _NUM + r")(?![\w.])")
_BAR = re.compile(
    r"(?P<pct>\d{1,3})%\|(?P<bar>[^|]*)\|\s*(?P<n>\d+(?:\.\d+)?[kMG]?)/(?P<total>\d+(?:\.\d+)?[kMG]?)"
    r"(?:\s*\[(?P<elapsed>[\d:]+)(?:<(?P<remaining>[\d:?]+))?(?:,\s*(?P<rate>[\d.?]+|\?)\s*(?P<unit>it/s|s/it))?)?"
)
_NOTOTAL = re.compile(
    r"(?P<n>\d+)it\s*\[(?P<elapsed>[\d:]+)(?:,\s*(?P<rate>[\d.?]+|\?)\s*(?P<unit>it/s|s/it))?"
)


def _num(s: str | None) -> float | None:
    if s is None:
        return None
    try:
        return float(s)
    except ValueError:
        return None


def _count(s: str | None) -> int | None:
    if not s:
        return None
    mult = 1
    if s[-1] in "kMG":
        mult = {"k": 1000, "M": 1_000_000, "G": 1_000_000_000}[s[-1]]
        s = s[:-1]
    try:
        return int(float(s) * mult)
    except ValueError:
        return None


@dataclass
class TqdmFrame:
    raw: str
    epoch: int | None = None
    phase: str | None = None
    loss: float | None = None
    std: float | None = None
    lr: float | None = None
    metrics: dict[str, float | None] = field(default_factory=dict)
    n: int | None = None
    total: int | None = None
    percent: float | None = None
    elapsed_s: float | None = None
    remaining_s: float | None = None
    rate_it_s: float | None = None

    @property
    def has_epoch(self) -> bool:
        return self.epoch is not None

    @property
    def nan(self) -> bool:
        return self.loss is not None and not math.isfinite(self.loss)

    def as_dict(self) -> dict[str, Any]:
        return {k: v for k, v in self.__dict__.items() if k != "raw"}


def clean_frame(text: str) -> str:
    text = _ANSI.sub("", text)
    if "\r" in text:
        parts = [p for p in text.split("\r") if p.strip()]
        text = parts[-1] if parts else ""
    return text.strip()


def parse_frame(text: str | None) -> TqdmFrame | None:
    """Parse one tqdm frame. Returns None when there is nothing recognisable in it."""
    if not text:
        return None
    s = clean_frame(text)
    if not s:
        return None
    f = TqdmFrame(raw=s)
    bar = _BAR.search(s)
    desc = s
    if bar:
        desc = s[: bar.start()]
        f.percent = _num(bar.group("pct"))
        f.n = _count(bar.group("n"))
        f.total = _count(bar.group("total"))
        f.elapsed_s = parse_hms(bar.group("elapsed")) if bar.group("elapsed") else None
        rem = bar.group("remaining")
        f.remaining_s = parse_hms(rem) if rem and "?" not in rem else None
        rate, unit = bar.group("rate"), bar.group("unit")
    else:
        nt = _NOTOTAL.search(s)
        rate = unit = None
        if nt:
            desc = s[: nt.start()]
            f.n = _count(nt.group("n"))
            f.elapsed_s = parse_hms(nt.group("elapsed"))
            rate, unit = nt.group("rate"), nt.group("unit")
    r = _num(rate) if rate and "?" not in rate else None
    if r is not None and unit == "s/it":
        r = 1.0 / r if r > 0 else None
    f.rate_it_s = r

    for m in _PAIR.finditer(desc):
        key, val = m.group(1), _num(m.group(2))
        lk = key.lower()
        if lk == "epoch":
            if val is not None and math.isfinite(val):
                f.epoch = int(val)
            continue
        if lk == "lr":
            f.lr = val
            continue
        phase, _, name = key.partition("_")
        if phase in ("train", "valid") and name:
            f.phase = f.phase or phase
            if name == "loss":
                f.loss = val
            elif name == "std":
                f.std = val
            else:
                f.metrics[name] = val
    if f.epoch is None and f.n is None and f.loss is None:
        return None
    if f.percent is None and f.n is not None and f.total:
        f.percent = 100.0 * f.n / f.total
    return f


def latest_frame(text: str | None, current_frame: str | None = None, require_epoch: bool = True) -> TqdmFrame | None:
    """The newest parseable training frame: the live ``current_frame`` first, then the log's last lines."""
    if current_frame:
        f = parse_frame(current_frame)
        if f and (f.has_epoch or not require_epoch):
            return f
    if text:
        for line in reversed(text.splitlines()[-400:]):
            if "%|" not in line and "it [" not in line and "Epoch" not in line:
                continue
            f = parse_frame(line)
            if f and (f.has_epoch or not require_epoch):
                return f
    return None
