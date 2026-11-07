"""A stand-in for `python -m credit.cli train -c CONFIG` that emits real CREDIT events (run via CREDIT_REMOTE_LOCAL_CMD).

Env: FAKE_EPOCHS (3), FAKE_BATCHES (5), FAKE_STEP_S (0.05), FAKE_FAIL ("" or "oom"), FAKE_SLEEP (extra seconds at end).
"""

import csv
import os
import sys
import time

import yaml
from credit.events import EventSink

cfg = sys.argv[sys.argv.index("-c") + 1]
conf = yaml.safe_load(open(cfg))
save_loc = conf["save_loc"]
os.makedirs(save_loc, exist_ok=True)
epochs = int(os.environ.get("FAKE_EPOCHS", "3"))
batches = int(os.environ.get("FAKE_BATCHES", "5"))
step = float(os.environ.get("FAKE_STEP_S", "0.05"))
sink = EventSink(conf={"events": {"progress_every_s": 0, "alive_every_s": 1}})
sink.process_started(1)
sink.start_alive()
rows = []
try:
    for epoch in range(epochs):
        results = {"train_loss": []}
        for b in range(1, batches + 1):
            time.sleep(step)
            results["train_loss"].append(1.0 / (epoch + 1) + 0.01 * b)
            loss = sum(results["train_loss"]) / len(results["train_loss"])
            sys.stdout.write(f"\rEpoch: {epoch} train_loss: {loss:.6f} lr: 0.000100000000: "
                             f"{int(100 * b / batches):3d}%|##| {b}/{batches} [00:01<00:01,  5.00it/s]")
            sys.stdout.flush()
            sink.train_progress(epoch, results, b, batches, lr=1e-4)
        sys.stdout.write("\n")
        if os.environ.get("FAKE_FAIL") == "oom" and epoch == 1:
            raise RuntimeError("CUDA out of memory. Tried to allocate 2.00 GiB")
        row = {"epoch": epoch, "train_loss": 1.0 / (epoch + 1), "valid_loss": 1.2 / (epoch + 1), "lr": 1e-4}
        rows.append(row)
        tmp = os.path.join(save_loc, "training_log.csv.tmp")
        with open(tmp, "w", newline="") as f:
            w = csv.DictWriter(f, fieldnames=["index", *row])
            w.writeheader()
            for i, r in enumerate(rows):
                w.writerow({"index": i, **r})
        os.replace(tmp, os.path.join(save_loc, "training_log.csv"))
        sink.emit("train.epoch", {"epoch": epoch, "row": row})
        ckpt = os.path.join(save_loc, "checkpoint.pt")
        open(ckpt, "wb").write(b"x")
        sink.emit("checkpoint.saved", {"path": ckpt, "epoch": epoch, "kind": "latest"})
    sink.emit("train.stopped", {"reason": "completed", "epoch": epochs - 1})
    deadline = time.time() + float(os.environ.get("FAKE_SLEEP", "0"))
    while time.time() < deadline:
        time.sleep(0.05)
except Exception as exc:
    import traceback

    traceback.print_exc()
    sink.error(exc)
    sys.exit(1)
