from credit_mcp.core.cursors import merge_cursors


def test_merge_max_per_key():
    a = {"run": {"mtime": 5, "size": 10}, "events": {"a.jsonl": 100, "b.jsonl": 5},
         "csv": {"rows": 3, "size": 30}, "logs": {"1": {"path": "/l", "off": 50, "size": 60}}}
    b = {"run": {"mtime": 4, "size": 12}, "events": {"a.jsonl": 90, "c.jsonl": 7},
         "csv": {"rows": 2, "size": 99}, "logs": {"1": {"path": "/l", "off": 70, "size": 70}, "2": {"off": 1}}}
    m = merge_cursors(a, b)
    assert m["run"] == {"mtime": 5, "size": 12}
    assert m["events"] == {"a.jsonl": 100, "b.jsonl": 5, "c.jsonl": 7}
    assert m["csv"]["rows"] == 3
    assert m["logs"]["1"]["off"] == 70 and m["logs"]["2"] == {"off": 1}


def test_merge_with_null():
    c = {"events": {"x": 1}}
    assert merge_cursors(None, c) == c
    assert merge_cursors(c, None) == c


def test_new_log_path_wins():
    a = {"logs": {"1": {"path": "/old", "off": 500}}}
    b = {"logs": {"1": {"path": "/new", "off": 10}}}
    assert merge_cursors(a, b)["logs"]["1"]["path"] == "/new"
