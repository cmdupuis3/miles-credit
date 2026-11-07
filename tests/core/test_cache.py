"""Two processes sharing one cache: WAL, busy_timeout, BEGIN IMMEDIATE, unique seq, (run_id, file, off) dedupe."""

import subprocess
import sys
import textwrap

from credit_mcp.core.cache import Cache

WRITER = textwrap.dedent('''
    import sys
    from credit_mcp.core.cache import Cache
    c = Cache(sys.argv[1])
    who = sys.argv[2]
    for i in range(300):
        c.insert_event("r1", "h", {"type": "x", "ts": "t", "file": f"{who}.proc.jsonl", "off": i, "data": {"i": i}})
        c.insert_event("r1", "h", {"type": "y", "ts": "t", "file": "shared.proc.jsonl", "off": i % 100, "data": {}})
        c.set_cursor("r1", {"events": {f"{who}.proc.jsonl": i}})
        c.insert_event(None, "h", {"type": "sync.completed", "ts": "t", "data": {}}, dedupe=False)
''')


def test_two_processes_share_cache(tmp_path):
    db = tmp_path / "cache.sqlite"
    Cache(db).close()
    procs = [subprocess.Popen([sys.executable, "-c", WRITER, str(db), w]) for w in ("a", "b")]
    assert [p.wait(timeout=120) for p in procs] == [0, 0]
    c = Cache(db)
    assert c.conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
    assert c.count_events("r1", "x") == 600
    assert c.count_events("r1", "y") == 100  # overlapping deliveries deduped
    assert c.count_events(None, "sync.completed") == 600  # synthetic events never dedupe
    seqs = [e["seq"] for e in c.events_after(0, limit=10_000)]
    assert seqs == sorted(seqs) and len(seqs) == len(set(seqs)) == 1300
    assert c.get_cursor("r1")["events"] == {"a.proc.jsonl": 299, "b.proc.jsonl": 299}  # merged, not clobbered


def test_log_frame_coalesced_and_cursor_reset(tmp_path):
    c = Cache(tmp_path / "c.sqlite")
    for i in range(5):
        c.insert_event("r", "h", {"type": "log.frame", "ts": "t", "data": {"job_key": "1", "frame": str(i)}},
                       dedupe=False)
    frames = c.events_of("r", ["log.frame"])
    assert len(frames) == 1 and frames[0]["data"]["frame"] == "4"
    c.set_cursor("r", {"csv": {"rows": 10}, "logs": {"1": {"path": "/p", "off": 500}}})
    c.set_cursor("r", {"csv": {"rows": 2}, "logs": {"1": {"path": "/p", "off": 5}}}, reset_csv=True, reset_logs=["1"])
    assert c.get_cursor("r")["csv"]["rows"] == 2 and c.get_cursor("r")["logs"]["1"]["off"] == 5
    c.set_cursor("r", {"csv": {"rows": 1}})
    assert c.get_cursor("r")["csv"]["rows"] == 2
