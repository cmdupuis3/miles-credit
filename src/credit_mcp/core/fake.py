"""A protocol-faithful, in-process fake of ``credit.remote`` (remote-protocol.md) for tests and demos.

``FakeHPC`` keeps a real directory tree (ledger, run dirs, event files, ``training_log.csv``, scheduler logs) under a
tmp dir, a fake scheduler, and a fake clock; ``FakeTransport`` plugs it into core as a host. Faces tests can do::

    hpc = FakeHPC(tmp_path / "hpc")
    svc = Service(home=tmp_path / "home", transports={"fake": FakeTransport("fake", hpc)}, auto_sync=False)
    await svc.start()
    run_id = hpc.create_run(jobs=2, epochs_total=4, epochs_per_job=2)
    hpc.start_job(run_id, 1); hpc.train_epoch(run_id, 1, epoch=0)
    snap = await svc.get_run(run_id, max_age_s=0)

Test knobs: ``online``, ``needs_login``, ``fail[verb] = (code, message[, data])``, ``policy`` (``hello.policy``, e.g.
budgets), ``calls`` (verb log), ``drop_streams()``, ``stall_streams()``.
"""

from __future__ import annotations

import asyncio
import contextlib
import csv
import fnmatch
import hashlib
import io
import json
import math
import os
import re
import secrets
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import yaml

from ..models import ConnectionStatus
from .settings import HostProfile
from .timeutil import iso, parse_ts
from .transport import Stream, Transport, TransportError

FINAL_JOB = {"finished", "gone"}


class FakeClock:
    def __init__(self, start: datetime | None = None):
        self.t = start or datetime(2026, 10, 30, 12, 0, 0, tzinfo=timezone.utc)

    def __call__(self) -> datetime:
        return self.t

    def advance(self, seconds: float) -> datetime:
        self.t = self.t + timedelta(seconds=seconds)
        return self.t


def _sanitize(v: Any) -> Any:
    if isinstance(v, float) and not math.isfinite(v):
        return "NaN" if math.isnan(v) else ("Infinity" if v > 0 else "-Infinity")
    if isinstance(v, dict):
        return {k: _sanitize(x) for k, x in v.items()}
    if isinstance(v, list):
        return [_sanitize(x) for x in v]
    return v


def _dumps(obj: Any) -> str:
    return json.dumps(_sanitize(obj), allow_nan=False)


def _sha(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


class RemoteErr(Exception):
    def __init__(self, code: str, message: str, data: dict[str, Any] | None = None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.data = data


class FakeHPC:
    def __init__(self, root: str | os.PathLike, clock: FakeClock | None = None, user: str = "fakeuser"):
        self.root = Path(root)
        self.clock = clock or FakeClock()
        self.user = user
        self.credit_home = self.root / "credit_home"
        self.home = self.root / "home"
        (self.credit_home / "runs").mkdir(parents=True, exist_ok=True)
        self.home.mkdir(parents=True, exist_ok=True)
        self.ledger = self.credit_home / "runs" / "index.jsonl"
        self.ledger.touch()
        self.jobs: dict[str, dict[str, Any]] = {}
        self.online = True
        self.needs_login = False
        self.fail: dict[str, tuple[Any, ...]] = {}
        self.policy: dict[str, Any] | None = None
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.csv_settle_s = 0.0
        self.max_bytes_default = 4 * 1024 * 1024
        self.ping_s = 15.0
        self.streams: list[FakeStream] = []
        self._next_job = 5000
        self.system = "local"

    # ------------------------------------------------------------------ helpers
    def now(self) -> str:
        return iso(self.clock())  # type: ignore[return-value]

    def _ledger_entries(self) -> list[dict[str, Any]]:
        out = []
        for line in self.ledger.read_text().splitlines():
            with contextlib.suppress(ValueError):
                out.append(json.loads(line))
        return out

    def run_dirs(self) -> dict[str, Path]:
        out: dict[str, Path] = {}
        for e in self._ledger_entries():
            if e.get("removed"):
                out.pop(e["run_id"], None)
            elif e.get("run_dir"):
                out[e["run_id"]] = Path(e["run_dir"])
        return out

    def run_dir(self, run_id: str) -> Path:
        d = self.run_dirs().get(run_id)
        if d is None:
            raise RemoteErr("not_found", f"unknown run {run_id}")
        return d

    def run_json(self, run_id: str) -> dict[str, Any]:
        return json.loads((self.run_dir(run_id) / "run.json").read_text())

    def _write_run_json(self, run_id: str, rj: dict[str, Any]) -> None:
        p = self.run_dir(run_id) / "run.json"
        tmp = p.with_suffix(".tmp")
        tmp.write_text(json.dumps(rj, indent=1))
        os.replace(tmp, p)

    def _append(self, path: Path, obj: dict[str, Any]) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "a") as f:
            f.write(_dumps(obj) + "\n")

    def emit(self, run_id: str, job_key: str | None, writer: str, typ: str, data: dict[str, Any] | None = None,
             ts: str | None = None, host: str = "dec0001") -> None:  # fmt: skip
        fname = "submit.jsonl" if writer == "submit" else f"{job_key}.{writer}.jsonl"
        ev = {"v": 1, "ts": ts or self.now(), "type": typ,
              "src": {"writer": writer, "job": job_key, "host": host, "rank": 0}, "data": data or {}}  # fmt: skip
        self._append(self.run_dir(run_id) / "events" / fname, ev)

    def write_partial(self, run_id: str, job_key: str, writer: str, text: str) -> None:
        """Append bytes without a newline (a writer mid-line)."""
        p = self.run_dir(run_id) / "events" / f"{job_key}.{writer}.jsonl"
        with open(p, "a") as f:
            f.write(text)

    def job_of(self, run_id: str, index: int) -> dict[str, Any]:
        for j in self.run_json(run_id)["jobs"]:
            if j["index"] == index:
                return j
        raise KeyError(index)

    # ------------------------------------------------------------------ scenario API
    def create_run(
        self,
        kind: str = "train",
        name: str = "exp",
        jobs: int = 1,
        epochs_total: int | None = 4,
        epochs_per_job: int | None = 2,
        scheduler: str = "pbs",
        created_by: str = "cli",
        walltime: str = "01:00:00",
        save_loc: str | None = None,
        run_id: str | None = None,
        parent_run_id: str | None = None,
    ) -> str:
        ts = self.clock()
        run_id = run_id or f"{kind}-{ts.strftime('%Y%m%dT%H%M%S')}-{secrets.token_hex(2)}"
        sl = Path(save_loc) if save_loc else self.home / "runs" / run_id
        rd = sl / ".credit" / "runs" / run_id
        rd.mkdir(parents=True, exist_ok=True)
        (rd / "events").mkdir(exist_ok=True)
        (rd / "scripts").mkdir(exist_ok=True)
        log_dir = sl / "logs"
        log_dir.mkdir(parents=True, exist_ok=True)
        cfg = sl / "config.yml"
        if not cfg.exists():
            cfg.write_text(f"save_loc: {sl}\ntrainer:\n  epochs: {epochs_total}\n  num_epoch: {epochs_per_job}\n")
        (rd / "config.yml").write_text(cfg.read_text())
        entry = {"v": 1, "run_id": run_id, "run_dir": str(rd), "kind": kind, "name": name, "config": str(cfg),
                 "save_loc": str(sl), "created": iso(ts), "created_by": created_by}  # fmt: skip
        if parent_run_id:
            entry["parent_run_id"] = parent_run_id
        with open(self.ledger, "a") as f:
            f.write(json.dumps(entry) + "\n")
        rj = {
            "v": 1, "run_id": run_id, "name": name, "kind": kind, "created": iso(ts), "created_by": created_by,
            "config": str(cfg), "config_snapshot": "config.yml", "config_sha256": _sha(cfg.read_bytes()),
            "save_loc": str(sl),
            "target": {"scheduler": scheduler, "cluster": "derecho", "server": "desched1", "queue": "main",
                       "account": "NAML0001", "nodes": 1, "gpus": 4, "cpus": 64, "mem": "480GB",
                       "walltime": walltime, "log_dir": str(log_dir)},
            "epochs_total": epochs_total if kind == "train" else None,
            "epochs_per_job": epochs_per_job if kind == "train" else None,
            "jobs": [], "cancelled": None,
        }  # fmt: skip
        if parent_run_id:
            rj["parent_run_id"] = parent_run_id
        (rd / "run.json").write_text(json.dumps(rj, indent=1))
        self.emit(run_id, None, "submit", "run.created", {"kind": kind, "created_by": created_by})
        prev = None
        for i in range(1, jobs + 1):
            self._next_job += 1
            key = str(self._next_job)
            job_id = f"{key}.desched1" if scheduler == "pbs" else (key if scheduler == "slurm" else f"local-{key}")
            if scheduler == "local":
                key = job_id
            j = {"index": i, "job_id": job_id, "job_key": key, "depends_on": prev, "config": str(cfg),
                 "script": f"scripts/job-{i}.sh", "submitted": self.now()}  # fmt: skip
            rj["jobs"].append(j)
            (rd / "scripts" / f"job-{i}.sh").write_text("#!/bin/bash\necho fake\n")
            self.jobs[job_id] = {"state": "queued" if i == 1 else "held", "raw_state": "Q" if i == 1 else "H",
                                 "exit_status": None, "exec_host": None, "estimated_start": None,
                                 "walltime_used": None, "walltime_limit": walltime, "comment": None,
                                 "hold_types": None if i == 1 else "s", "run_id": run_id}  # fmt: skip
            self.emit(run_id, None, "submit", "job.submitted",
                      {"index": i, "job_id": job_id, "job_key": key, "depends_on": prev})  # fmt: skip
            prev = job_id
        self._write_run_json(run_id, rj)
        return run_id

    def set_job(self, run_id: str, index: int, **fields: Any) -> None:
        self.jobs[self.job_of(run_id, index)["job_id"]].update(fields)

    def start_job(self, run_id: str, index: int, host: str = "dec0001", proc: bool = True) -> str:
        j = self.job_of(run_id, index)
        self.jobs[j["job_id"]].update(state="running", raw_state="R", exec_host=host, walltime_used="00:00:00",
                                      hold_types=None)  # fmt: skip
        self.emit(run_id, j["job_key"], "script", "job.started", {"host": host})
        if proc:
            self.emit(run_id, j["job_key"], "proc", "process.started",
                      {"pid": 1234, "world_size": 4, "credit_version": "fake", "torch_version": "x", "gpus": 4})  # fmt: skip
        return j["job_key"]

    def finish_job(self, run_id: str, index: int, code: int = 0, release_next: bool = True) -> None:
        j = self.job_of(run_id, index)
        self.emit(run_id, j["job_key"], "script", "job.exited", {"code": code})
        self.jobs[j["job_id"]].update(state="finished", raw_state="F", exit_status=code)
        nxt = [x for x in self.run_json(run_id)["jobs"] if x["index"] > index]
        for x in nxt:
            js = self.jobs[x["job_id"]]
            if code != 0:
                js.update(state="gone", raw_state=None)  # afterok chain removed (and forgotten)
            elif release_next and x["index"] == index + 1:
                js.update(state="queued", raw_state="Q", hold_types=None)

    def signal_job(self, run_id: str, index: int, signal: str = "TERM", walltime: bool = False) -> None:
        j = self.job_of(run_id, index)
        self.emit(run_id, j["job_key"], "script", "job.signaled", {"signal": signal})
        js = self.jobs[j["job_id"]]
        js.update(state="finished", raw_state="F", exit_status=271)
        if walltime:
            js.update(walltime_used=js.get("walltime_limit"), comment="job killed: walltime 3610 exceeded limit 3600")
        for x in self.run_json(run_id)["jobs"]:
            if x["index"] > index:
                self.jobs[x["job_id"]].update(state="gone", raw_state=None)

    def append_log(self, run_id: str, job_key: str, text: str) -> Path:
        rj = self.run_json(run_id)
        p = Path(rj["target"]["log_dir"]) / f"{job_key}.log"
        with open(p, "a", newline="") as f:
            f.write(text)
        return p

    def write_csv(self, run_id: str, rows: list[dict[str, Any]]) -> None:
        sl = Path(self.run_json(run_id)["save_loc"])
        cols: list[str] = []
        for r in rows:
            for k in r:
                if k not in cols:
                    cols.append(k)
        buf = io.StringIO()
        w = csv.writer(buf, lineterminator="\n")
        w.writerow(["index", *cols])
        for i, r in enumerate(rows):
            w.writerow([i, *[r.get(c, "") for c in cols]])
        p = sl / "training_log.csv"
        tmp = p.with_suffix(".tmp")
        tmp.write_text(buf.getvalue())
        os.replace(tmp, p)

    def csv_rows(self, run_id: str) -> list[dict[str, Any]]:
        p = Path(self.run_json(run_id)["save_loc"]) / "training_log.csv"
        if not p.exists():
            return []
        rows = list(csv.DictReader(io.StringIO(p.read_text())))
        for r in rows:
            r.pop("index", None)
        return rows

    def train_epoch(
        self,
        run_id: str,
        index: int,
        epoch: int,
        batches: int = 10,
        step_s: float = 5.0,
        train_loss: float = 1.0,
        valid_loss: float | None = 1.1,
        progress_events: bool = True,
        alive: bool = True,
        tqdm: bool = True,
        proc: bool = True,
    ) -> None:
        """Simulate one epoch: progress events (every step_s), alive, tqdm frames, train.epoch, checkpoint, CSV."""
        j = self.job_of(run_id, index)
        jk = j["job_key"]
        js = self.jobs[j["job_id"]]
        if not proc:  # CREDIT without EventSink: only the CSV and the tqdm bar
            progress_events = alive = False
        for b in range(1, batches + 1):
            self.clock.advance(step_s)
            if progress_events:
                self.emit(run_id, jk, "proc", "train.progress", {
                    "epoch": epoch, "batch": b, "batches": batches,
                    "loss": {"mean": train_loss, "min": train_loss, "max": train_loss, "n": 1},
                    "loss_epoch": train_loss, "metrics": {}, "lr": 1e-4, "grad_norm": 1.0, "samples_per_s": 10.0})  # fmt: skip
            if tqdm:
                pct = int(100 * b / batches)
                self.append_log(run_id, jk, f"\rEpoch: {epoch} train_loss: {train_loss:.6f} lr: 0.000100000000: "
                                            f"{pct:3d}%|###| {b}/{batches} [00:{b:02d}<00:01,  2.00it/s]")  # fmt: skip
            if alive and b % max(1, int(60 / step_s)) == 0:
                self.emit(run_id, jk, "proc", "alive", {})
            used = (parse_ts(self.now()) - parse_ts(self._started_at(run_id, jk))).total_seconds()  # type: ignore[operator]
            js["walltime_used"] = f"{int(used // 3600):02d}:{int(used % 3600 // 60):02d}:{int(used % 60):02d}"
        if tqdm:
            self.append_log(run_id, jk, "\n")
        row = {"epoch": epoch, "train_loss": train_loss, "valid_loss": valid_loss if valid_loss is not None else "",
               "lr": 1e-4}  # fmt: skip
        if proc:
            self.emit(run_id, jk, "proc", "train.epoch", {"epoch": epoch, "row": row})
        rows = self.csv_rows(run_id) + [row]
        self.write_csv(run_id, rows)
        ckpt = Path(self.run_json(run_id)["save_loc"]) / "checkpoint.pt"
        ckpt.write_bytes(b"ckpt")
        if proc:
            self.emit(run_id, jk, "proc", "checkpoint.saved", {"path": str(ckpt), "epoch": epoch, "kind": "latest"})

    def _started_at(self, run_id: str, jk: str) -> str:
        p = self.run_dir(run_id) / "events" / f"{jk}.script.jsonl"
        if p.exists():
            for line in p.read_text().splitlines():
                ev = json.loads(line)
                if ev["type"] == "job.started":
                    return ev["ts"]
        return self.now()

    def stop_training(self, run_id: str, index: int, reason: str, epoch: int) -> None:
        jk = self.job_of(run_id, index)["job_key"]
        self.emit(run_id, jk, "proc", "train.stopped", {"reason": reason, "epoch": epoch})

    def error(self, run_id: str, index: int, exc_type: str, message: str, tb: str = "") -> None:
        jk = self.job_of(run_id, index)["job_key"]
        self.emit(run_id, jk, "proc", "error", {"exc_type": exc_type, "message": message, "traceback_tail": tb})

    # ------------------------------------------------------------------ streams
    def drop_streams(self) -> None:
        for s in list(self.streams):
            s.drop()

    def stall_streams(self) -> None:
        for s in list(self.streams):
            s.stalled = True

    # ------------------------------------------------------------------ protocol
    async def handle(self, verb: str, request: dict[str, Any] | None) -> dict[str, Any]:
        request = request or {}
        self.calls.append((verb, request))
        if verb in self.fail:
            code, msg, data = (*self.fail[verb], None)[:3]
            return {"ok": False, "protocol": 1, "error": {"code": code, "message": msg, "fix": None, "data": data}}
        fn = getattr(self, f"v_{verb}", None)
        if fn is None:
            return {"ok": False, "protocol": 1, "error": {"code": "bad_request", "message": f"unknown verb {verb}",
                                                          "fix": None}}  # fmt: skip
        try:
            res = fn(request)
            if asyncio.iscoroutine(res):
                res = await res
        except RemoteErr as e:
            return {"ok": False, "protocol": 1, "error": {"code": e.code, "message": e.message, "fix": None,
                                                          "data": e.data}}  # fmt: skip
        return json.loads(_dumps({"ok": True, "protocol": 1, "result": res}))

    def v_hello(self, req: dict[str, Any]) -> dict[str, Any]:
        return {"protocol": 1, "credit_version": "fake", "python": "3.12", "host": "fakehost", "user": self.user,
                "system": self.system, "schedulers": {"pbs": True, "slurm": False}, "pbs_bin": "/opt/pbs/bin",
                "credit_home": str(self.credit_home), "allowed_roots": [str(self.home)], "repo_root": None,
                **({"policy": self.policy} if self.policy is not None else {})}  # fmt: skip

    # ---- sync / deltas
    def v_sync(self, req: dict[str, Any]) -> dict[str, Any]:
        off = int(req.get("ledger_offset") or 0)
        data = self.ledger.read_bytes()
        reset = off > len(data)
        if reset:
            off = 0
        chunk = data[off:]
        end = chunk.rfind(b"\n") + 1
        lines = []
        for line in chunk[:end].splitlines():
            with contextlib.suppress(ValueError):
                lines.append(json.loads(line))
        runs: dict[str, Any] = dict(req.get("runs") or {})
        for e in lines:
            if not e.get("removed"):
                runs.setdefault(e["run_id"], None)
        progress = req.get("progress", "all")
        max_bytes = int(req.get("max_bytes") or self.max_bytes_default)
        deltas = {
            rid: self.delta(rid, cur, progress=progress, log_tail_bytes=int(req.get("log_tail_bytes") or 65536),
                            max_bytes=max_bytes, include_run=True)  # fmt: skip
            for rid, cur in runs.items()
        }
        sched: dict[str, Any] = {}
        if req.get("scheduler", True):
            for rid in runs:
                with contextlib.suppress(RemoteErr, FileNotFoundError):
                    for j in self.run_json(rid)["jobs"]:
                        js = self.jobs.get(j["job_id"])
                        if js is None:
                            sched[j["job_id"]] = {"state": "gone", "raw_state": None}
                        else:
                            sched[j["job_id"]] = {k: v for k, v in js.items() if k != "run_id"}
        out = {"as_of": self.now(), "ledger_offset": off + end, "ledger": lines, "runs": deltas,
               "scheduler": sched, "scheduler_errors": {}}  # fmt: skip
        if reset:
            out["ledger_reset"] = True
        return out

    def delta(self, run_id: str, cursor: dict[str, Any] | None, progress: str = "all", log_tail_bytes: int = 65536,
              max_bytes: int = 4 * 1024 * 1024, include_run: bool = True) -> dict[str, Any]:  # fmt: skip
        cur = json.loads(json.dumps(cursor)) if cursor else {}
        rd = self.run_dirs().get(run_id)
        if rd is None or not rd.exists():
            return {"run": None, "events": [], "csv": None, "logs": {}, "cursor": cursor, "missing": True, "more": False}
        new_cur: dict[str, Any] = {"run": cur.get("run"), "events": dict(cur.get("events") or {}),
                                   "csv": cur.get("csv"), "logs": dict(cur.get("logs") or {})}  # fmt: skip
        out: dict[str, Any] = {"run": None, "events": [], "csv": None, "logs": {}, "missing": False, "more": False,
                               "csv_pending": False}  # fmt: skip
        st = (rd / "run.json").stat()
        rc = cur.get("run")
        if include_run and (rc is None or rc.get("mtime") != st.st_mtime or rc.get("size") != st.st_size):
            out["run"] = json.loads((rd / "run.json").read_text())
            new_cur["run"] = {"mtime": st.st_mtime, "size": st.st_size}
        budget = max_bytes
        evs: list[dict[str, Any]] = []
        for p in sorted((rd / "events").glob("*.jsonl")):
            start = int(new_cur["events"].get(p.name, 0))
            raw = p.read_bytes()[start:]
            pos = start
            file_evs: list[tuple[int, dict[str, Any], int]] = []
            for line in raw.split(b"\n")[:-1]:  # last piece is a partial line (or empty)
                ln = len(line) + 1
                try:
                    ev = json.loads(line)
                except ValueError:
                    pos += ln
                    continue
                ev["file"] = p.name
                ev["off"] = pos
                file_evs.append((pos, ev, ln))
                pos += ln
            if progress in ("latest", "none"):
                keep: list[dict[str, Any]] = []
                last_idx: dict[str, int] = {}
                for i, (_, ev, _) in enumerate(file_evs):
                    if ev.get("type") in ("train.progress", "train.vars"):
                        last_idx[ev["type"]] = i
                for i, (_, ev, _) in enumerate(file_evs):
                    if ev.get("type") in ("train.progress", "train.vars"):
                        if progress == "none" or last_idx.get(ev["type"]) != i:
                            continue
                    keep.append(ev)
                evs += keep
                new_cur["events"][p.name] = pos
            else:
                stop = start
                for off, ev, ln in file_evs:
                    if budget - ln < 0 and evs:
                        out["more"] = True
                        break
                    budget -= ln
                    evs.append(ev)
                    stop = off + ln
                new_cur["events"][p.name] = stop
        evs.sort(key=lambda e: (e.get("ts") or "", e["file"], e["off"]))
        out["events"] = evs
        # csv
        rj = json.loads((rd / "run.json").read_text())
        csvp = Path(rj["save_loc"]) / "training_log.csv"
        if csvp.exists():
            cst = csvp.stat()
            cc = cur.get("csv") or {}
            text = csvp.read_text()
            age = datetime.now().timestamp() - cst.st_mtime
            changed = cc.get("size") != cst.st_size or cc.get("mtime") != cst.st_mtime
            if changed and not (text.endswith("\n") and age >= self.csv_settle_s):
                out["csv_pending"] = True  # withheld until it settles (remote-protocol.md "RunDelta")
            elif changed:
                lines = text.splitlines()
                header, body = lines[0], lines[1:]
                hsha = _sha(header.encode())
                fsha = _sha(body[0].encode()) if body else None
                reset = (cc.get("header_sha") not in (None, hsha) or (cc.get("first_row_sha") not in (None, fsha))
                         or len(body) < int(cc.get("rows") or 0))  # fmt: skip
                first = 0 if reset else int(cc.get("rows") or 0)
                cols = next(csv.reader([header]))
                rows = [[_num(x) for x in r] for r in csv.reader(body[first:])]
                out["csv"] = {"columns": cols, "rows": rows, "first_row": first, "reset": reset}
                new_cur["csv"] = {"rows": len(body), "size": cst.st_size, "mtime": cst.st_mtime, "header_sha": hsha,
                                  "first_row_sha": fsha}  # fmt: skip
        # logs
        for j in rj.get("jobs") or []:
            jk = j["job_key"]
            lp = Path(rj["target"]["log_dir"]) / f"{jk}.log"
            if not lp.exists():
                continue
            lc = new_cur["logs"].get(jk) or {}
            entry = read_log(lp, int(lc.get("off") or 0) if lc.get("path") == str(lp) else 0, log_tail_bytes)
            if entry is None:
                continue
            out["logs"][jk] = entry
            new_cur["logs"][jk] = {"path": str(lp), "off": entry["offset"], "size": lp.stat().st_size}
        out["cursor"] = new_cur
        return out

    # ---- follow
    def v_follow(self, req: dict[str, Any]) -> dict[str, Any]:  # pragma: no cover - streaming only
        raise RemoteErr("bad_request", "follow is a streaming verb")

    # ---- files
    def _check_path(self, path: str) -> Path:
        p = Path(path).resolve()
        if not str(p).startswith(str(self.root.resolve())):
            raise RemoteErr("forbidden_path", f"{path} is outside the allowed roots")
        return p

    def v_read(self, req: dict[str, Any]) -> dict[str, Any]:
        p = self._check_path(req["path"])
        if not p.is_file():
            raise RemoteErr("not_found", f"{p} not found")
        b = p.read_bytes()
        off, ln = int(req.get("offset") or 0), int(req.get("length") or 1048576)
        part = b[off : off + ln]
        try:
            data, enc = part.decode("utf-8"), "utf-8"
        except UnicodeDecodeError:
            import base64

            data, enc = base64.b64encode(part).decode(), "base64"
        return {"path": str(p), "size": len(b), "mtime": p.stat().st_mtime, "sha256": _sha(b), "offset": off,
                "data": data, "encoding": enc, "eof": off + len(part) >= len(b)}  # fmt: skip

    def v_ls(self, req: dict[str, Any]) -> dict[str, Any]:
        p = self._check_path(req["path"])
        if not p.is_dir():
            raise RemoteErr("not_found", f"{p} not found")
        ents = []
        for c in sorted(p.iterdir()):
            if fnmatch.fnmatch(c.name, req.get("pattern") or "*"):
                st = c.stat()
                ents.append({"name": c.name, "type": "dir" if c.is_dir() else "file", "size": st.st_size,
                             "mtime": st.st_mtime})  # fmt: skip
        lim = int(req.get("limit") or 1000)
        return {"path": str(p), "entries": ents[:lim], "truncated": len(ents) > lim}

    def v_write(self, req: dict[str, Any]) -> dict[str, Any]:
        p = self._check_path(req["path"])
        if p.suffix not in (".yml", ".yaml"):
            raise RemoteErr("forbidden_path", "write accepts only .yml/.yaml")
        cur = _sha(p.read_bytes()) if p.exists() else None
        if cur != req.get("if_sha256"):
            raise RemoteErr("conflict", f"{p}: sha256 is {cur}, expected {req.get('if_sha256')}")
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_suffix(p.suffix + ".tmp")
        tmp.write_text(req["text"])
        os.replace(tmp, p)
        return {"path": str(p), "sha256": _sha(p.read_bytes())}

    def v_logs(self, req: dict[str, Any]) -> dict[str, Any]:
        rj = self.run_json(req["run_id"])
        jobs = rj.get("jobs") or []
        jk = req.get("job_key")
        cands = [j["job_key"] for j in jobs if jk in (None, j["job_key"])]
        for k in reversed(cands):
            lp = Path(rj["target"]["log_dir"]) / f"{k}.log"
            if lp.exists():
                size = lp.stat().st_size
                e = read_log(lp, max(0, size - int(req.get("tail_bytes") or 65536)), 1 << 30)
                text = (e or {}).get("text", "")
                if req.get("grep"):
                    rx = re.compile(req["grep"])
                    text = "".join(line + "\n" for line in text.splitlines() if rx.search(line))
                return {"job_key": k, "path": str(lp), "text": text, "current_frame": (e or {}).get("current_frame"),
                        "offset": (e or {}).get("offset", size)}  # fmt: skip
        return {"job_key": None, "path": None, "text": "", "current_frame": None, "offset": None}

    def v_history(self, req: dict[str, Any]) -> dict[str, Any]:
        rd = self.run_dir(req["run_id"])
        evs = []
        for p in sorted((rd / "events").glob("*.proc.jsonl")):
            for line in p.read_text().splitlines():
                with contextlib.suppress(ValueError):
                    ev = json.loads(line)
                    if ev.get("type") == "train.progress":
                        evs.append(ev)
        t0, t1 = parse_ts(req.get("t0")), parse_ts(req.get("t1"))
        evs = [e for e in evs if (t0 is None or parse_ts(e["ts"]) >= t0) and (t1 is None or parse_ts(e["ts"]) <= t1)]
        evs.sort(key=lambda e: e["ts"])
        fields = req.get("fields") or ["loss.mean"]
        n = max(1, int(req.get("buckets") or 1500))
        if not evs:
            return {"t": [], "fields": {f: {"min": [], "mean": [], "max": []} for f in fields}, "points": 0}
        ta, tb = parse_ts(evs[0]["ts"]), parse_ts(evs[-1]["ts"])
        span = max((tb - ta).total_seconds(), 1e-9)  # type: ignore[operator]
        buckets: dict[int, list[dict[str, Any]]] = {}
        for e in evs:
            i = min(n - 1, int((parse_ts(e["ts"]) - ta).total_seconds() / span * n))  # type: ignore[operator]
            buckets.setdefault(i, []).append(e)
        t, out = [], {f: {"min": [], "mean": [], "max": []} for f in fields}
        for i in sorted(buckets):
            b = buckets[i]
            t.append(b[-1]["ts"])
            for f in fields:
                vals = [v for v in (_dig(e["data"], f) for e in b) if isinstance(v, (int, float))]
                out[f]["min"].append(min(vals) if vals else None)
                out[f]["mean"].append(sum(vals) / len(vals) if vals else None)
                out[f]["max"].append(max(vals) if vals else None)
        return {"t": t, "fields": out, "points": len(evs)}

    def v_cancel(self, req: dict[str, Any]) -> dict[str, Any]:
        rid = req["run_id"]
        scope = req.get("scope", "all")
        rj = self.run_json(rid)
        cancelled = []
        for j in rj["jobs"]:
            js = self.jobs.get(j["job_id"])
            if js is None or js["state"] in FINAL_JOB:
                continue
            if scope == "pending" and js["state"] == "running":
                continue
            if js["state"] == "running":
                self.emit(rid, j["job_key"], "script", "job.signaled", {"signal": "TERM"})
                js.update(state="finished", raw_state="F", exit_status=271)
            else:
                js.update(state="gone", raw_state=None)
            cancelled.append(j["job_id"])
        self.emit(rid, None, "submit", "run.cancelled", {"scope": scope, "job_ids": cancelled})
        rj["cancelled"] = {"at": self.now(), "scope": scope, "job_ids": cancelled}
        self._write_run_json(rid, rj)
        return {"cancelled": cancelled, "errors": {}}

    def v_plan(self, req: dict[str, Any]) -> dict[str, Any]:
        cfgp = self._check_path(req["config"])
        if not cfgp.exists():
            raise RemoteErr("not_found", f"{cfgp} not found")
        conf = yaml.safe_load(cfgp.read_text()) or {}
        opts = req.get("options") or {}
        run_id = req.get("run_id") or f"{req['kind']}-{self.clock().strftime('%Y%m%dT%H%M%S')}-{secrets.token_hex(2)}"
        save_loc = str(conf.get("save_loc") or self.home / "runs" / run_id)
        tr = conf.get("trainer") or {}
        n_jobs = int(opts.get("chain") or opts.get("jobs") or 1)
        scripts = [f"#!/bin/bash\n# {run_id} job {i}\nexport CREDIT_RUN_ID={run_id}\n" for i in range(1, n_jobs + 1)]
        request = {**req, "run_id": run_id}
        plan = {
            "run_id": run_id, "run_dir": f"{save_loc}/.credit/runs/{run_id}", "kind": req["kind"],
            "config": str(cfgp), "config_sha256": _sha(cfgp.read_bytes()), "save_loc": save_loc,
            "name": Path(save_loc).name,
            "target": {"scheduler": req.get("scheduler", "pbs"), "cluster": req.get("cluster"),
                       "gpus": opts.get("gpus") or 4, "nodes": opts.get("nodes") or 1,
                       "walltime": opts.get("walltime") or "01:00:00", "log_dir": f"{save_loc}/logs"},
            "epochs_total": tr.get("epochs"), "epochs_per_job": tr.get("num_epoch"),
            "jobs": [{"index": i + 1, "script": s, "config": str(cfgp), "depends_on_index": i or None}
                     for i, s in enumerate(scripts)],
            "warnings": [], "gpu_hours_estimate": 4.0 * n_jobs,
            "cli": f"credit submit -c {cfgp} --chain {n_jobs}",
            "request": request, "scripts_sha256": [_sha(s.encode()) for s in scripts], "log_dir": f"{save_loc}/logs",
        }  # fmt: skip
        if opts.get("resume_from"):
            plan["parent_run_id"] = opts["resume_from"]
        return {"plan": plan}

    def v_submit(self, req: dict[str, Any]) -> dict[str, Any]:
        r = req["request"]
        replanned = self.v_plan(r)["plan"]
        if replanned["config_sha256"] != req.get("config_sha256") or replanned["scripts_sha256"] != req.get(
            "scripts_sha256"
        ):
            raise RemoteErr("conflict", "config or scripts changed since planning")
        rid = r["run_id"]
        if rid in self.run_dirs():
            rj = self.run_json(rid)
            return {"run_id": rid, "run_dir": str(self.run_dir(rid)),
                    "jobs": [{k: j[k] for k in ("index", "job_id", "job_key")} for j in rj["jobs"]],
                    "errors": [], "already_submitted": True}  # fmt: skip
        tr = replanned
        self.create_run(kind=r["kind"], name=tr["name"], jobs=len(tr["jobs"]), epochs_total=tr["epochs_total"],
                        epochs_per_job=tr["epochs_per_job"], scheduler=r.get("scheduler", "pbs"),
                        created_by=req.get("created_by", "mcp"), save_loc=tr["save_loc"], run_id=rid,
                        parent_run_id=tr.get("parent_run_id"))  # fmt: skip
        rj = self.run_json(rid)
        return {"run_id": rid, "run_dir": str(self.run_dir(rid)),
                "jobs": [{k: j[k] for k in ("index", "job_id", "job_key")} for j in rj["jobs"]], "errors": []}  # fmt: skip

    def v_adopt(self, req: dict[str, Any]) -> dict[str, Any]:
        sl = self._check_path(req["save_loc"])
        rid = self.create_run(kind=req.get("kind") or "train", name=req.get("name") or sl.name, jobs=0,
                              save_loc=str(sl), created_by="mcp")  # fmt: skip
        return {"run_id": rid, "run_dir": str(self.run_dir(rid))}

    def v_check(self, req: dict[str, Any]) -> dict[str, Any]:
        text = req.get("yaml")
        if text is None and req.get("config"):
            text = self._check_path(req["config"]).read_text()
        findings = []
        try:
            conf = yaml.safe_load(text or "") or {}
            if "trainer" not in conf:
                findings.append({"severity": "warning", "where": "trainer", "message": "no trainer block", "fix": None})
        except yaml.YAMLError as e:
            findings.append({"severity": "error", "where": "yaml", "message": str(e), "fix": None})
        return {"report": {"config": req.get("config"), "errors": sum(f["severity"] == "error" for f in findings),
                           "warnings": sum(f["severity"] == "warning" for f in findings), "findings": findings},
                "derived": {"n_jobs": 1}}  # fmt: skip

    def v_components(self, req: dict[str, Any]) -> dict[str, Any]:
        kinds = {"models": ["wxformer", "fuxi"], "trainers": ["era5-gen2"], "datasets": ["era5"], "preblocks": [],
                 "postblocks": [], "losses": ["mse"], "metrics": ["rmse"]}  # fmt: skip
        if req.get("key"):
            return {"kind": req.get("kind"), "key": req["key"], "class": "Fake", "module": "credit.fake", "doc": "",
                    "params": [{"name": "dim", "default": 64, "annotation": "int", "required": False}]}  # fmt: skip
        if req.get("kind"):
            return {"kinds": {req["kind"]: kinds.get(req["kind"], [])}}
        return {"kinds": kinds}

    def v_build_config(self, req: dict[str, Any]) -> dict[str, Any]:
        text = yaml.safe_dump(req.get("state") or {}, sort_keys=False)
        return {"yaml": text, "path": req.get("path"), "written": False}

    def v_docs(self, req: dict[str, Any]) -> dict[str, Any]:
        pages = {"quickstart": "# Quickstart\n", "training": "# Training\n"}
        if req.get("page"):
            if req["page"] not in pages:
                raise RemoteErr("not_found", f"no page {req['page']}")
            return {"page": req["page"], "text": pages[req["page"]]}
        return {"pages": sorted(pages)}

    def v_examples(self, req: dict[str, Any]) -> dict[str, Any]:
        ex = {"smoke": "# smoke example\ntrainer:\n  epochs: 2  # total\n  num_epoch: 1\n"}
        if req.get("name"):
            if req["name"] not in ex:
                raise RemoteErr("not_found", f"no example {req['name']}")
            return {"name": req["name"], "text": ex[req["name"]]}
        return {"examples": sorted(ex)}

    def v_convert(self, req: dict[str, Any]) -> dict[str, Any]:
        raise RemoteErr("unsupported", "convert is not supported by the fake")

    def v_render(self, req: dict[str, Any]) -> dict[str, Any]:
        raise RemoteErr("unsupported", "render is not supported by the fake")

    def v_diagnose(self, req: dict[str, Any]) -> dict[str, Any]:
        rj = self.run_json(req["run_id"])
        jobs = rj.get("jobs") or []
        jk = req.get("job_key") or (jobs[-1]["job_key"] if jobs else None)
        for j in reversed(jobs):
            if (Path(rj["target"]["log_dir"]) / f"{j['job_key']}.log").exists() and req.get("job_key") is None:
                jk = j["job_key"]
                break
        text = ""
        if jk:
            lp = Path(rj["target"]["log_dir"]) / f"{jk}.log"
            if lp.exists():
                text = lp.read_text(errors="replace")
        tb = None
        i = text.rfind("Traceback (most recent call last):")
        if i >= 0:
            tb = text[i:]
        banners = [line.strip() for line in text.splitlines()
                   if any(k in line for k in ("DATA LOADING HANG DETECTED", "CUDA out of memory",
                                              "RendezvousConnectionError"))]  # fmt: skip
        js = self.jobs.get(next((j["job_id"] for j in jobs if j["job_key"] == jk), ""), {})
        return {"job_key": jk, "exit_status": js.get("exit_status"), "signal": None, "traceback": tb,
                "banners": banners, "excerpt": text[-2000:]}  # fmt: skip

    def v_outputs(self, req: dict[str, Any]) -> dict[str, Any]:
        rj = self.run_json(req["run_id"])
        sl = Path(rj["save_loc"])
        cps = [{"path": str(p), "size": p.stat().st_size, "mtime": p.stat().st_mtime} for p in sorted(sl.glob("*.pt"))]
        return {"checkpoints": cps, "forecast_dir": None, "files": [], "truncated": False}


def _num(x: str) -> Any:
    try:
        v = float(x)
    except ValueError:
        return x
    return _sanitize(v)


def _dig(d: Any, path: str) -> Any:
    for k in path.split("."):
        if not isinstance(d, dict):
            return None
        d = d.get(k)
    return d


def read_log(path: Path, off: int, cap: int) -> dict[str, Any] | None:
    """Log reading per remote-protocol.md "Log text" (None when there is nothing new)."""
    b = path.read_bytes()
    reset = False
    if len(b) < off:
        off, reset = 0, True
    data = b[off:]
    base = off
    truncated = False
    if len(data) > cap:
        skip = len(data) - cap
        data = data[skip:]
        base += skip
        truncated = True
        cands = [i for i in (data.find(b"\n"), data.find(b"\r")) if i >= 0]
        if cands:  # drop the first partial segment
            c = min(cands)
            data = data[c + 1 :]
            base += c + 1
    if not data and not reset:
        return None
    last = max(data.rfind(b"\n"), data.rfind(b"\r"))
    consumed = data[: last + 1] if last >= 0 else b""
    new_off = base + len(consumed)
    text = consumed.decode("utf-8", "replace").replace("\r\n", "\n")
    complete = text.split("\n")[:-1]
    out_text = "".join(line.rsplit("\r", 1)[-1] + "\n" for line in complete)
    whole = data.decode("utf-8", "replace").replace("\r\n", "\n")
    after_nl = whole[whole.rfind("\n") + 1 :]
    frame = None
    if "\r" in after_nl:
        frame = after_nl.rsplit("\r", 1)[-1] or after_nl.rstrip("\r").rsplit("\r", 1)[-1] or None
    frame = frame[-4096:] if frame else None
    if not out_text and frame is None and not reset and new_off == off:
        return None
    return {"path": str(path), "text": out_text, "current_frame": frame, "offset": new_off, "truncated": truncated,
            "reset": reset}  # fmt: skip


class FakeStream(Stream):
    def __init__(self, hpc: FakeHPC):
        self.hpc = hpc
        self.queue: asyncio.Queue[dict[str, Any] | None] = asyncio.Queue()
        self.cursors: dict[str, Any] = {}
        self.interval_s = 2.0
        self.log_tail_bytes = 16384
        self.task: asyncio.Task | None = None
        self.closed = False
        self.stalled = False
        self._rc: int | None = None
        self.controls: list[dict[str, Any]] = []
        hpc.streams.append(self)

    async def send(self, obj: dict[str, Any]) -> None:
        if self.closed:
            raise TransportError("crashed", "stream closed")
        self.controls.append(obj)
        if "runs" in obj:
            self.cursors = dict(obj["runs"])
            self.interval_s = float(obj.get("interval_s") or self.interval_s)
            self.log_tail_bytes = int(obj.get("log_tail_bytes") or self.log_tail_bytes)
            await self.queue.put({"type": "hello", "protocol": 1, "ts": self.hpc.now()})
            self.task = asyncio.create_task(self._loop())
        if "add" in obj:
            self.cursors.update(obj["add"])
        if "remove" in obj:
            for r in obj["remove"]:
                self.cursors.pop(r, None)
        if "interval_s" in obj and "runs" not in obj:
            self.interval_s = float(obj["interval_s"])

    async def _loop(self) -> None:
        last_frame = asyncio.get_running_loop().time()
        while not self.closed:
            await asyncio.sleep(self.interval_s)
            if self.closed:
                return
            if self.stalled:
                continue
            runs: dict[str, Any] = {}
            for rid, cur in list(self.cursors.items()):
                try:
                    d = self.hpc.delta(rid, cur, progress="all", log_tail_bytes=self.log_tail_bytes)
                except RemoteErr as e:
                    await self.queue.put({"type": "error", "run_id": rid, "error": {"code": e.code,
                                                                                   "message": e.message}})  # fmt: skip
                    continue
                d.pop("more", None)
                d.pop("csv_pending", None)
                if d["run"] or d["events"] or d["csv"] or d["logs"]:
                    runs[rid] = d
                self.cursors[rid] = d["cursor"]
            now = asyncio.get_running_loop().time()
            if runs:
                await self.queue.put(json.loads(_dumps({"type": "frame", "ts": self.hpc.now(), "runs": runs})))
                last_frame = now
            elif now - last_frame >= self.hpc.ping_s:
                await self.queue.put({"type": "ping", "ts": self.hpc.now()})
                last_frame = now

    def drop(self) -> None:
        self.closed = True
        self._rc = 255
        self.queue.put_nowait(None)
        if self.task:
            self.task.cancel()

    async def readline(self) -> dict[str, Any] | None:
        if self.closed and self.queue.empty():
            return None
        return await self.queue.get()

    async def close(self, timeout_s: float = 5.0) -> None:
        if not self.closed:
            self.closed = True
            self._rc = 0
            self.queue.put_nowait(None)
        if self.task:
            self.task.cancel()
            with contextlib.suppress(BaseException):
                await self.task
        with contextlib.suppress(ValueError):
            self.hpc.streams.remove(self)

    @property
    def returncode(self) -> int | None:
        return self._rc


class FakeTransport(Transport):
    """A Transport backed by a ``FakeHPC`` (no subprocesses)."""

    kind = "ssh"

    def __init__(self, name: str, hpc: FakeHPC, python: str = "/fake/python"):
        super().__init__(HostProfile(name=name, transport="ssh", ssh=f"{name}.fake", python=python))
        self.hpc = hpc

    def login_command(self) -> str:
        return f"ssh -o ControlMaster=yes -o ControlPath=/tmp/credit-mcp-0/%C -o ControlPersist=8h -fN {self.profile.ssh}"

    def _gate(self) -> None:
        if not self.hpc.online:
            raise TransportError("unreachable", f"Cannot reach {self.host}: Network is unreachable", returncode=255)
        if self.hpc.needs_login:
            raise TransportError("needs_login", f"Permission denied (publickey,keyboard-interactive) on {self.host}",
                                 returncode=255)  # fmt: skip

    async def call(self, verb: str, request: dict[str, Any] | None, timeout_s: float = 60) -> dict[str, Any]:
        self._gate()
        await asyncio.sleep(0)
        return await self.hpc.handle(verb, request)

    async def open_stream(self, verb: str) -> Stream:
        self._gate()
        self.hpc.calls.append((verb, {}))
        return FakeStream(self.hpc)

    async def status(self) -> ConnectionStatus:
        if not self.hpc.online:
            return ConnectionStatus(host=self.host, state="unreachable", detail="Network is unreachable")
        if self.hpc.needs_login:
            return ConnectionStatus(host=self.host, state="needs_login", detail="no master",
                                    login_command=self.login_command())  # fmt: skip
        return ConnectionStatus(host=self.host, state="connected", detail="fake master", master_age_s=60.0)
