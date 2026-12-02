"""Check frozen checkpoint metadata and benchmark Store layout without importing GPU libraries."""

import hashlib
import json
import os
import runpy
from pathlib import Path
import socket
import time

ROOT = Path(__file__).resolve().parent.parent
BASELINE = ROOT / "experiments/three-model-switching/weight-store-and-sleep-l2"
REPRO = BASELINE / "reproduce"


def read(path):
    return json.loads(path.read_bytes())


def digest(path):
    with path.open("rb") as stream:
        sha = hashlib.sha256()
        for chunk in iter(lambda: stream.read(8 * 1024**2), b""):
            sha.update(chunk)
        return sha.hexdigest()


def verify_checkpoint(model, code):
    model = model.resolve(strict=True)
    spec = read(REPRO / "plans/B1/S1/P.json")["workers"][code]
    validator = runpy.run_path(str(BASELINE / "runtime/rebuild.py"))["verify_checkpoint"]
    validator(spec | {"checkpoint": str(model)})
    return model


def verify_store(store, code, role, candidate=False):
    store = store.resolve(strict=True)
    receipt = read(BASELINE / "runtime/receipts/independent-image-import-20261202.json")
    expected = next(row for row in receipt["records"][role]["store_artifacts"] if row["model"] == code)
    files = [f for f in store.rglob("*") if f.is_file()]
    if any(f.is_symlink() for f in store.rglob("*")):
        raise ValueError("Store tree contains a symbolic link")
    ranks = [f"rank_{i}" for i in range(8)]
    if sorted(p.name for p in store.glob("rank_*") if p.is_dir()) != ranks:
        raise ValueError("Store tree does not have exactly eight rank directories")
    observed = {"files": len(files), "bytes": sum(f.stat().st_size for f in files)}
    complete = store / "COMPLETE.json"
    if complete.is_file():
        observed["complete_sha256"] = digest(complete)
    if candidate:
        # Kimi's verified candidate uses a separate local marker, written only after all ranks return.
        if code != "K" and not complete.is_file():
            raise ValueError("conversion candidate lacks COMPLETE.json")
    else:
        if any(observed.get(k) != expected[k] for k in ("files", "bytes")):
            raise ValueError("Store count or byte total differs from the archived role artifact")
        if "complete_sha256" in expected and observed.get("complete_sha256") != expected["complete_sha256"]:
            raise ValueError("Store completion digest differs from the frozen loader contract")
    if code == "K":
        checkpoint_config = read(REPRO / "plans/B1/S1/P.json")["workers"]["K"]["checkpoint_identity"]
        if digest(store / "config.json") != checkpoint_config["metadata_sha256"]["config.json"]:
            raise ValueError("Kimi Store config differs")
        for rank in ranks:
            directory = store / rank
            shards = sorted(directory.glob("tensor.data_*"))
            if ([f.name for f in shards] != [f"tensor.data_{i}" for i in range(8)]
                    or sum(f.stat().st_size for f in shards) != 77125095424
                    or digest(directory / "tensor_index.json")
                    != "859fcbe7d013c533213a59737b9e837d59dc9980ce406f305ec89615b2bd88a5"):
                raise ValueError(f"Kimi packed payload/index mismatch: {rank}")
    return observed


def guard(path):
    record = read(path)
    if (record.get("purpose") != "store-conversion"
            or socket.gethostname() != record["identity"]["container_id"][:12]
            or not record["armed_ns"] < time.monotonic_ns() < record["deadline_ns"]):
        raise ValueError("the current container requires its armed Store conversion guard")
    if os.environ.get("HF_HUB_OFFLINE") != "1":
        raise ValueError("set HF_HUB_OFFLINE=1 and use the approved local checkpoint")
    return record["deadline_ns"]


def write_once(path, data):
    with path.open("x", encoding="utf-8") as stream:
        json.dump(data, stream, indent=2)
        stream.write("\n")
