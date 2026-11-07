import math

import pytest

from credit_mcp.core.tqdm_parse import latest_frame, parse_frame

TRAIN = ("Epoch: 3 train_loss: 0.412000 train_acc: 0.910000 train_std: 0.100000 lr: 0.000310000000:  24%|██▍       "
         "| 1200/5000 [12:34<39:48,  1.59it/s]")


def test_full_train_frame():
    f = parse_frame(TRAIN)
    assert (f.epoch, f.phase, f.loss, f.std, f.lr) == (3, "train", 0.412, 0.1, 0.00031)
    assert f.metrics == {"acc": 0.91}
    assert (f.n, f.total, f.percent) == (1200, 5000, 24.0)
    assert f.elapsed_s == 754 and f.remaining_s == 2388 and f.rate_it_s == pytest.approx(1.59)


@pytest.mark.parametrize(
    "text,expect",
    [
        ("Epoch: 12 valid_loss: nan valid_acc: 0.5:  100%|##########| 50/50 [00:10<00:00,  4.00s/it]",
         {"epoch": 12, "phase": "valid", "n": 50, "rate_it_s": 0.25}),
        ("\x1b[A Epoch: 1 train_loss: 1.2e-03 lr: 1e-05: 3%|▎ | 3/100 [00:01<?, ?it/s]",
         {"epoch": 1, "loss": 0.0012, "remaining_s": None, "rate_it_s": None}),
        ("Epoch: 2 train_loss: 0.5 lr: 0.000100000000: 1200it [12:34, 1.59it/s]", {"n": 1200, "total": None}),
        ("Epoch: 7 train_loss: 0.3", {"epoch": 7, "n": None}),
        ("old\rEpoch: 1 train_loss: 2.0 lr: 0.1:  10%|#| 1/10 [1:02:03<9:18:27, 0.01it/s]",
         {"epoch": 1, "loss": 2.0, "elapsed_s": 3723}),
        ("Epoch: 4 train_loss: inf lr: 0.1:  10%|#| 1/10 [00:01<00:09, 1.00it/s]", {"loss": math.inf}),
    ],
)
def test_variants(text, expect):
    f = parse_frame(text)
    for k, v in expect.items():
        assert getattr(f, k) == v, k


def test_nan_flag_and_garbage():
    assert parse_frame("Epoch: 1 train_loss: nan lr: 0.1: 1%|| 1/100 [00:01<01:00, 1.0it/s]").nan
    assert parse_frame("INFO: loading data") is None
    assert parse_frame("") is None


def test_latest_frame_prefers_current_then_log():
    log = "INFO start\n" + TRAIN.replace("Epoch: 3", "Epoch: 2") + "\nINFO:credit Beginning epoch 3\n"
    assert latest_frame(log, None).epoch == 2
    assert latest_frame(log, TRAIN).epoch == 3
    assert latest_frame("no frames here\n", "garbage") is None
