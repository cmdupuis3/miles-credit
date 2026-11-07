import pytest

from credit_mcp.core.configedit import apply_ops, parse_path, unified_diff
from credit_mcp.models import EditOp
from credit_mcp.service_api import ServiceError

CFG = """\
# CREDIT config
save_loc: /glade/x  # where outputs go
data: &data_sources
  source:
    ERA5:
      levels: [1, 2, 3]
      variables:
        - U
        - V
trainer:
  num_epoch: 5   # epochs per job
  epochs: 70
  scheduler:
    scheduler_type: linear-warmup-cosine
valid_data: *data_sources
"""


def op(o, p, v=None):
    return EditOp(op=o, path=p, value=v)


def test_parse_path():
    assert parse_path("a.b.0") == ["a", "b", 0]
    assert parse_path("a.b[2].c") == ["a", "b", 2, "c"]
    assert parse_path("a.x\\.y") == ["a", "x.y"]
    with pytest.raises(ServiceError):
        parse_path("")


def test_set_preserves_comments_and_anchors():
    out = apply_ops(CFG, [op("set", "trainer.num_epoch", 10)])
    assert "# CREDIT config" in out and "# where outputs go" in out and "# epochs per job" in out
    assert "&data_sources" in out and "*data_sources" in out
    assert "num_epoch: 10" in out
    diff = unified_diff(CFG, out, "/c.yml")
    changed = [ln for ln in diff.splitlines() if ln[:1] in "+-" and ln[:3] not in ("---", "+++")]
    assert changed == ["-  num_epoch: 5   # epochs per job", "+  num_epoch: 10  # epochs per job"]
    assert "+  num_epoch: 10" in diff


def test_list_index_set_append_delete_merge():
    out = apply_ops(CFG, [
        op("set", "data.source.ERA5.variables.1", "T"),
        op("set", "data.source.ERA5.variables.2", "Q"),  # == len -> append
        op("delete", "trainer.epochs"),
        op("merge", "trainer.scheduler", {"warmup_steps": 1000}),
        op("merge", "data.source.ERA5.levels", [4]),
        op("set", "trainer.new.deep.key", True),
    ])
    import yaml
    d = yaml.safe_load(out)
    assert d["data"]["source"]["ERA5"]["variables"] == ["U", "T", "Q"]
    assert "epochs" not in d["trainer"]
    assert d["trainer"]["scheduler"] == {"scheduler_type": "linear-warmup-cosine", "warmup_steps": 1000}
    assert d["data"]["source"]["ERA5"]["levels"] == [1, 2, 3, 4]
    assert d["trainer"]["new"]["deep"]["key"] is True
    assert "        - U" in out  # sequence indentation kept


@pytest.mark.parametrize("bad", [op("delete", "trainer.nope"), op("set", "data.source.ERA5.variables.9", 1),
                                 op("set", "save_loc.x", 1), op("merge", "trainer.num_epoch", {"a": 1})])
def test_errors(bad):
    with pytest.raises(ServiceError) as e:
        apply_ops(CFG, [bad])
    assert e.value.code == "bad_request"


def test_bad_yaml():
    with pytest.raises(ServiceError) as e:
        apply_ops("a: [1, 2\n", [op("set", "a", 1)])
    assert e.value.code == "config_error"


FLOW = """# top
data:
  levels: [10, 50, 100]   # hPa
  vars: [t, u]
  nested: {a: 1, b: 2}  # flow map
  block:
  - x
  - y
"""


def test_replacing_flow_collections_keeps_flow_style():
    out = apply_ops(FLOW, [EditOp(op="set", path="data.levels", value=[10, 50, 100, 200]),
                           EditOp(op="set", path="data.nested", value={"a": 3, "b": 2}),
                           EditOp(op="merge", path="data", value={"vars": ["t", "u", "v"]})])
    assert "  levels: [10, 50, 100, 200] # hPa\n" in out  # the comment moves only as far as the line grew
    assert "  nested: {a: 3, b: 2}  # flow map\n" in out
    assert "  vars: [t, u, v]\n" in out
    assert out.startswith("# top\n")


def test_block_and_new_lists_stay_block():
    out = apply_ops(FLOW, [EditOp(op="set", path="data.block", value=["x", "y", "z"]),
                           EditOp(op="set", path="data.fresh", value=[1, 2])])
    assert "  block:\n  - x\n  - y\n  - z\n" in out
    assert "  fresh:\n  - 1\n  - 2\n" in out
    assert "  levels: [10, 50, 100]   # hPa\n" in out  # untouched


ANCHORED = """trainer:
  epochs: &epochs 3   # total
  learning_rate: &lr 1.0e-03
  mode: &mode none
  levels: &lv [1, 2]
scheduler:
  total: *epochs
  base_lr: *lr
  mode: *mode
  levels: *lv
"""


def test_setting_an_anchored_value_keeps_the_anchor_and_its_aliases():
    out = apply_ops(ANCHORED, [op("set", "trainer.epochs", 10), op("set", "trainer.learning_rate", 0.0005),
                               op("set", "trainer.mode", "fsdp"), op("set", "trainer.levels", [1, 2, 3])])
    assert "  epochs: &epochs 10   # total\n" in out or "  epochs: &epochs 10  # total\n" in out
    assert "  learning_rate: &lr 0.0005\n" in out
    assert "  mode: &mode fsdp\n" in out
    assert "  levels: &lv [1, 2, 3]\n" in out
    for alias in ("  total: *epochs\n", "  base_lr: *lr\n", "  mode: *mode\n", "  levels: *lv\n"):
        assert alias in out
    assert out.count("# total") == 1


def test_a_whole_number_replacing_a_float_stays_a_float():
    out = apply_ops("trainer:\n  grad_max_norm: 1.0\n  epochs: 10\n  levels: [1., 9.]\n  amp: false\n",
                    [op("set", "trainer.grad_max_norm", 2), op("set", "trainer.epochs", 12),
                     op("set", "trainer.levels.1", 19), op("set", "trainer.amp", True)])
    assert "grad_max_norm: 2.0\n" in out and "epochs: 12\n" in out and "amp: true\n" in out
    assert "levels: [1., 19.0]" in out
