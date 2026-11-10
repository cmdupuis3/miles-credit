"""Core's state derivation against the fixture shared with `credit status`
(remote-protocol.md "Shared state fixture")."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from credit_mcp.core.cache import job_key_of
from credit_mcp.core.health import SCRIPT_TYPES, RunFacts, derive
from credit_mcp.core.timeutil import iso

FIXTURE = Path(__file__).resolve().parents[3] / "miles-credit" / "tests" / "data" / "state_cases.json"
T0 = datetime(2026, 10, 30, 12, 0, tzinfo=timezone.utc)


def _cases() -> list[dict]:
    if not FIXTURE.exists():
        return []
    return json.loads(FIXTURE.read_text())


def facts_from_case(case: dict) -> RunFacts:
    run = dict(case.get("run") or {})
    jobs = []
    for j in run.get("jobs") or []:
        jk = str(j.get("job_key") or j.get("job_id"))
        jobs.append({**j, "job_key": jk, "job_id": str(j.get("job_id") or jk)})
    rj = {"v": 1, "run_id": case.get("name", "case"), "kind": case.get("kind", "train"), "name": case.get("name"),
          "jobs": jobs, "epochs_total": run.get("epochs_total"), "epochs_per_job": run.get("epochs_per_job"),
          "cancelled": run.get("cancelled"), "target": run.get("target") or {}}
    by_key = {j["job_key"]: j["job_id"] for j in jobs}
    sched = {}
    for k, st in (case.get("scheduler") or {}).items():
        sched[by_key.get(str(k), str(k))] = dict(st)
    events = []
    for i, ev in enumerate(case.get("events") or []):
        e = {"seq": i + 1, "ts": ev.get("ts") or iso(T0 + timedelta(seconds=i)), "type": ev["type"],
             "file": ev.get("file"), "off": i, "src": ev.get("src") or {}, "data": ev.get("data") or {}}
        e["job_key"] = job_key_of(e)
        events.append(e)
    f = RunFacts(run_id=rj["run_id"], host="case", run_json=rj, sched=sched)
    f.script_events = [e for e in events if e["type"] in SCRIPT_TYPES]
    f.stopped_events = [e for e in events if e["type"] == "train.stopped"]
    f.error_events = [e for e in events if e["type"] == "error"]
    canc = [e for e in events if e["type"] == "run.cancelled"]
    f.cancelled_event = canc[-1] if canc else None
    f.progress_events = [e for e in events if e["type"] == "train.progress"][-30:]
    f.epoch_events = [e for e in events if e["type"] == "train.epoch"]
    for e in events:
        if str(e.get("file") or "").endswith(".proc.jsonl"):
            p = f.proc.setdefault(e["job_key"], {"job_key": e["job_key"], "last_ts": None, "last_alive": None,
                                                 "started": None, "n": 0})
            p["n"] += 1
            p["last_ts"] = max(p["last_ts"] or "", e["ts"])
            if e["type"] == "alive":
                p["last_alive"] = e["ts"]
            if e["type"] == "process.started" and p["started"] is None:
                p["started"] = e["ts"]
    if case.get("csv_last_epoch") is not None:
        f.csv_columns, f.csv_rows = ["epoch"], [[float(case["csv_last_epoch"])]]
    f.has_child = bool(case.get("has_child"))
    f.as_of = iso(T0 + timedelta(seconds=len(events)))
    return f


CASES = _cases()


@pytest.mark.skipif(not CASES, reason=f"shared fixture not present: {FIXTURE}")
@pytest.mark.parametrize("case", CASES, ids=[c.get("name", str(i)) for i, c in enumerate(CASES)])
def test_shared_state_case(case):
    snap = derive(facts_from_case(case), T0 + timedelta(hours=1))
    assert snap.state == case["expect"], (case["name"], snap.detail)


def test_adapter_on_a_sample_case():
    """Runs even without the fixture: the example shape of remote-protocol.md "Shared state fixture" goes through the
    adapter."""
    case = {"name": "epochs_per_job, chain over", "kind": "train",
            "run": {"jobs": [{"index": 1, "job_key": "101"}], "epochs_total": 30, "epochs_per_job": 10,
                    "cancelled": None},
            "events": [{"file": "101.script.jsonl", "type": "job.started", "data": {"host": "x"}},
                       {"file": "101.proc.jsonl", "type": "train.stopped", "data": {"reason": "epochs_per_job",
                                                                                     "epoch": 9}},
                       {"file": "101.script.jsonl", "type": "job.exited", "data": {"code": 0}}],
            "scheduler": {"101": {"state": "finished", "exit_status": 0}},
            "csv_last_epoch": 9, "has_child": False, "expect": "stopped"}
    assert derive(facts_from_case(case), T0).state == "stopped"
