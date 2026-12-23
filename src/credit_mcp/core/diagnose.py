"""``diagnose_run`` rules.

Ported from the troubleshooting table in ``credit/cli/_ask.py`` (``_CREDIT_SYSTEM_PROMPT``), plus: CUDA OOM, the
preflight ``DATA LOADING HANG DETECTED`` banner, c10d ``RendezvousConnectionError``, NaN loss, walltime / TERM,
a cancelled ``afterok`` chain, ``KeyError`` on registry keys, and checkpoint-not-found.

Inputs are plain data: the snapshot, the remote ``diagnose`` result (traceback, banners, excerpt; remote-protocol.md
"diagnose") or a log tail, and the ``error`` event. ``diagnose(...)`` is pure so the rules are unit-testable.
"""

from __future__ import annotations

import math
import re
from typing import Any

from ..models import Diagnosis, Finding, RunSnapshot


def _f(severity: str, where: str, message: str, fix: str | None = None, config_key: str | None = None) -> Finding:
    """A finding; `config_key` only when the fix points at one obvious config key."""
    return Finding(severity=severity, where=where, message=message, fix=fix, config_key=config_key)  # type: ignore[arg-type]


def _epochs(n: int) -> str:
    return f"{n} epoch{'s' if n != 1 else ''}"


def _num(v: Any) -> float | None:
    try:
        x = float(v)
    except (TypeError, ValueError):
        return None
    return x


def diagnose(
    snap: RunSnapshot,
    remote: dict[str, Any] | None,
    log_text: str | None,
    csv_rows: list[dict[str, Any]] | None = None,
) -> Diagnosis:
    remote = remote or {}
    err = snap.error or {}
    traceback = remote.get("traceback") or err.get("traceback_tail") or None
    banners = [str(b) for b in remote.get("banners") or []]
    excerpt = remote.get("excerpt") or None
    text = "\n".join(
        x for x in [traceback or "", "\n".join(banners), excerpt or "", log_text or "",
                    f"{err.get('exc_type', '')}: {err.get('message', '')}" if err else ""] if x
    )  # fmt: skip
    low = text.lower()
    findings: list[Finding] = []
    nxt: list[str] = []
    rid = snap.run_id

    focus = None
    for j in snap.jobs:
        if j.started_at or j.exec_host:
            focus = j
    exit_status = remote.get("exit_status")
    if exit_status is None and focus is not None:
        exit_status = focus.exit_status
    signal = remote.get("signal") or (focus.signal if focus else None)

    # ---- CUDA OOM ---------------------------------------------------------
    if re.search(r"cuda out of memory|outofmemoryerror|cublas_status_alloc_failed|cuda error: out of memory", low):
        findings.append(_f(
            "error", "GPU memory",
            "The GPU ran out of memory (CUDA OOM).",
            "Lower trainer.train_batch_size, enable mixed precision (trainer.amp / mixed_precision) or activation "
            "checkpointing, or shard with trainer.mode: fsdp across more GPUs.",
            config_key="trainer.train_batch_size",
        ))  # fmt: skip
        nxt.append("edit_config: reduce trainer.train_batch_size, then resume_run")

    # ---- preflight hang banner / DataLoader OOM ---------------------------
    if "data loading hang detected" in low:
        findings.append(_f(
            "error", "trainer.thread_workers",
            "The preflight check found the first batch never arrived (DATA LOADING HANG DETECTED). Usually the "
            "DataLoader workers use too much RAM (workers × prefetch × batch × channels), or the data paths are slow "
            "or unreadable from the compute node.",
            "Set trainer.thread_workers: 1 (or 0 on Derecho multi-node) and trainer.prefetch_factor: 1; check the "
            "data paths are readable from compute nodes.",
            config_key="trainer.thread_workers",
        ))  # fmt: skip
        nxt.append("edit_config: trainer.thread_workers=1, trainer.prefetch_factor=1")
    elif re.search(r"dataloader worker \(pid[^)]*\) (is killed|exited unexpectedly)|killed by signal: killed", low):
        findings.append(_f(
            "error", "trainer.thread_workers",
            "A DataLoader worker was killed, typically by the host running out of RAM.",
            "Reduce trainer.thread_workers to 1 or 0, or trainer.prefetch_factor to 1.",
            config_key="trainer.thread_workers",
        ))  # fmt: skip

    # ---- rendezvous ---------------------------------------------------------
    if "rendezvousconnectionerror" in low or "rendezvoustimeouterror" in low:
        nodes = (snap.target or {}).get("nodes")
        findings.append(_f(
            "error", "launcher",
            "torchrun could not reach the c10d rendezvous"
            + (" — this is a single-node job using c10d rendezvous." if nodes in (1, None) else "."),
            "For one node, use --nodes 1 so `credit submit` generates `torchrun --standalone`; for multi-node, "
            "check the head-node address and that all nodes started.",
        ))  # fmt: skip

    # ---- NaN ----------------------------------------------------------------
    if "nan" in snap.health or snap.stop_reason == "nan" or re.search(r"\bloss (is|became) nan\b", low):
        findings.append(_f(
            "error", "loss",
            "The training loss became NaN.",
            "Check data.mean_path / data.std_path (bad normalization), lower the learning rate 10×, enable "
            "gradient clipping (trainer.grad_max_norm), and resume from the last good checkpoint.",
        ))  # fmt: skip

    # ---- walltime / TERM -------------------------------------------------------
    walltime = snap.stop_reason == "walltime" or "walltime" in low and ("exceeded" in low or "killed" in low) \
        or "due to time limit" in low
    if walltime:
        msg = "The job hit its walltime and was killed"
        if snap.last_checkpoint and snap.last_checkpoint.epoch is not None:
            msg += f"; the last checkpoint was saved after {_epochs(snap.last_checkpoint.epoch + 1)}"
        findings.append(_f(
            "warning", "trainer.num_epoch",
            msg + ".",
            "Lower trainer.num_epoch (epochs per job) so a job finishes inside its walltime, or ask for more "
            "walltime; then resume_run to continue from the checkpoint.",
            config_key="trainer.num_epoch",
        ))  # fmt: skip
        nxt.append(f"resume_run({rid})")
    elif signal == "TERM" and snap.state != "cancelled":
        findings.append(_f(
            "warning", "scheduler",
            "The job received SIGTERM (qdel, preemption, or walltime).",
            "If nobody cancelled it, compare walltime used with the limit; resume_run continues from the checkpoint.",
        ))  # fmt: skip

    # ---- afterok chain -------------------------------------------------------
    removed = [j for j in snap.jobs if j.state == "gone" and not j.started_at and not j.exec_host]
    if snap.state in ("failed", "stopped") and removed and focus is not None:
        later = [j.index for j in removed if j.index > focus.index]
        if later:
            findings.append(_f(
                "info", "chain",
                f"Jobs {', '.join(map(str, later))} were removed by the scheduler: that's normal, an afterok chain "
                "cancels the rest when a job fails.",
                "Fix the cause, then resume_run (or `credit submit --reload --chain N`) to restart the chain.",
            ))  # fmt: skip
            if f"resume_run({rid})" not in nxt:
                nxt.append(f"resume_run({rid})")

    # ---- registry KeyError -------------------------------------------------------
    m = re.search(r"KeyError: ['\"]([\w\-./]+)['\"]", text)
    if m:
        key = m.group(1)
        findings.append(_f(
            "error", "config",
            f"KeyError: '{key}' — an unknown registry key or config key (for example a scheduler or model type "
            "this CREDIT version doesn't have).",
            "Check spelling with list_components; if the key is new, the HPC environment has an old CREDIT: "
            "`pip install -e . --no-deps` in the repo.",
        ))  # fmt: skip

    # ---- checkpoint not found ----------------------------------------------------
    if re.search(r"(checkpoint[^\n]{0,120}(not found|no such file|does not exist))|"
                 r"(filenotfounderror[^\n]{0,200}checkpoint)", low):  # fmt: skip
        findings.append(_f(
            "error", "trainer.load_weights",
            "A checkpoint was expected but not found.",
            "For a first run set trainer.load_weights: False (and load_optimizer: False); otherwise check save_loc "
            "points at the run that wrote the checkpoint.",
            config_key="trainer.load_weights",
        ))  # fmt: skip

    # ---- loss scale / plateau (from the table's healthy-training notes) --------------
    rows = csv_rows or []
    losses = [_num(r.get("train_loss")) for r in rows]
    losses = [x for x in losses if x is not None and math.isfinite(x)]
    if losses and losses[-1] > 100:
        findings.append(_f(
            "warning", "data.mean_path",
            f"train_loss is {losses[-1]:.3g} (healthy runs are order 1 after the first epoch): likely bad "
            "normalization or wrong data paths.",
            "Check data.mean_path / data.std_path; run `credit plot --denorm` to sanity-check inputs.",
        ))  # fmt: skip
    if len(losses) >= 4 and all(abs(losses[-1] - x) / max(abs(x), 1e-12) < 0.005 for x in losses[-4:-1]):
        findings.append(_f(
            "info", "trainer.scheduler",
            "train_loss has not moved for 4 epochs.",
            "Check the scheduler config and warmup_steps; try a learning rate 10× lower; check EMA settings.",
        ))  # fmt: skip
    if "diverging" in snap.health:
        findings.append(_f("warning", "valid_loss", next((n for n in snap.health_notes if "valid_loss" in n),
                           "Validation loss is rising while training loss falls."),
                           "Consider early stopping, more regularization, or a lower learning rate."))  # fmt: skip
    if "lost" in snap.health:
        findings.append(_f("warning", "process", next((n for n in snap.health_notes if "reported" in n),
                           "The process stopped reporting."),
                           "Check the node with qstat -f; a hung NCCL collective or node failure is likely."))  # fmt: skip
    if "stalled" in snap.health:
        findings.append(_f("warning", "progress", next((n for n in snap.health_notes if "progress" in n),
                           "No progress."), "Look at get_logs for the last lines; a DataLoader hang is common."))  # fmt: skip

    # ---- generic traceback ---------------------------------------------------------
    exc_type = err.get("exc_type")
    if not exc_type and traceback:
        mm = re.findall(r"^(\w+(?:\.\w+)*(?:Error|Exception|Interrupt)):\s*(.*)$", traceback, re.M)
        if mm:
            exc_type = mm[-1][0]
    # A cancel or walltime kill makes torchrun raise SignalException (or Python a KeyboardInterrupt) and exit
    # non-zero; that traceback is the stop itself, not a separate failure.
    expected_stop = snap.state == "cancelled" or walltime or signal == "TERM"
    if expected_stop and exc_type and re.search(r"SignalException|KeyboardInterrupt", exc_type):
        exc_type = None
    if exc_type and not any(f.severity == "error" for f in findings):
        message = err.get("message") or ""
        findings.append(_f("error", "python", f"{exc_type}: {str(message)[:300]}".rstrip(": "),
                           "Read the traceback tail; get_logs(grep=...) finds the surrounding lines."))  # fmt: skip
    earlier = [j for j in snap.jobs if focus is not None and j.index < focus.index and j.exit_status not in (None, 0)]
    if earlier:
        findings.append(_f(
            "info", "chain",
            "Earlier job(s) in this run also failed: "
            + ", ".join(f"{j.job_id} (exit {j.exit_status})" for j in earlier) + ".",
            f"get_logs(run_id, job_key=...) shows their logs, e.g. job_key={earlier[-1].job_key}.",
        ))  # fmt: skip
    if exit_status not in (None, 0) and not findings and not expected_stop:
        findings.append(_f("error", "job", f"The job exited with status {exit_status} and no recognised cause.",
                           "Read the end of the log with get_logs."))  # fmt: skip
    if snap.error and snap.error.get("code") == "partial_submit":
        detail = "; ".join(map(str, snap.error.get("errors") or [])) or str(snap.error.get("message") or "")
        findings.append(_f("error", "submit", f"Some jobs of the chain failed to submit: {detail}",
                           "Check the scheduler for the job name before resubmitting; then re-plan or resume."))  # fmt: skip

    if not findings:
        summary = f"{snap.state}: no problems recognised." + (f" {snap.detail}" if snap.detail else "")
    else:
        top = next((f for f in findings if f.severity == "error"), findings[0])
        summary = f"{snap.state}: {top.message}"
    return Diagnosis(
        run_id=rid,
        summary=summary,
        findings=findings,
        exit_status=exit_status if isinstance(exit_status, int) else None,
        signal=signal,
        traceback_tail=(traceback or None) and str(traceback)[-6000:],
        log_excerpt=(excerpt or (log_text or "")[-4000:]) or None,
        suggested_next=nxt,
    )
