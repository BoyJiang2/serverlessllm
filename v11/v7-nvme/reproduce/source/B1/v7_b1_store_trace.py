"""Bind native Store cache outcomes to one new Worker startup on its own host."""
from collections import Counter
from hashlib import sha256
import re


LOOKUP = re.compile(r"\] SLLM_CACHE_LOOKUP path=(\S+) resident=([01]) bytes=(\d+)$")
COMPLETE = re.compile(r"\] SLLM_CACHE_COMPLETE path=(\S+) rc=0 resident=1$")
READ = re.compile(r"\] Finished loading model (\S+) from disk$")
CONFIRM = re.compile(r"\] Confirm model (\S+) replica ([a-f0-9-]{36}) success$")


def store_paths(model):
    prefix = f"pd-v6-store/{model}/"
    groups = ["groups/remainder/"] + [f"groups/expert_{n:04d}/" for n in range(61)] if model == "D" else [""]
    return {f"{prefix}{group}rank_{rank}" for group in groups for rank in range(8)}


def classify(hit_bytes, file_bytes):
    return "partial_hit" if hit_bytes and file_bytes else "full_hit" if hit_bytes else "full_miss"


def cache_trace(raw, model):
    expected = store_paths(model)
    lookups, completed, reads, confirms = {}, Counter(), Counter(), set()
    for line in raw.splitlines():
        if match := LOOKUP.search(line):
            path, resident, size = match.groups()
            if path in lookups or path not in expected or int(size) <= 0:
                raise ValueError("Store lookup does not belong to this model's unique rank/group paths")
            lookups[path] = resident == "1", int(size)
        elif match := COMPLETE.search(line):
            completed[match[1]] += 1
        elif match := READ.search(line):
            reads[match[1]] += 1
        elif match := CONFIRM.search(line):
            confirms.add(match[1])
    if set(lookups) != expected or completed != Counter(expected) or confirms != expected:
        raise ValueError("Store startup lacks the complete native lookup, host completion or GPU staging paths")
    misses = {path for path, (hit, _) in lookups.items() if not hit}
    if reads != Counter(misses):
        raise ValueError("Store file read completion does not match the native misses")
    hit_bytes = sum(size for hit, size in lookups.values() if hit)
    file_bytes = sum(size for hit, size in lookups.values() if not hit)
    return dict(cache_state=classify(hit_bytes, file_bytes), paths=len(expected),
                hit_paths=len(expected) - len(misses), missed_paths=len(misses),
                hit_bytes=hit_bytes, file_read_bytes=file_bytes, ranks=list(range(8)))


def check_trace_receipt(receipt, model, worker_cid, pool_cid):
    lengths = len(store_paths(model)), receipt["hit_paths"], receipt["missed_paths"]
    hit, file = receipt["hit_bytes"], receipt["file_read_bytes"]
    if (receipt["paths"] != lengths[0] or sum(lengths[1:]) != lengths[0] or min(*lengths, hit, file) < 0
            or bool(hit) != bool(lengths[1]) or bool(file) != bool(lengths[2])
            or receipt["cache_state"] != classify(hit, file) or receipt["ranks"] != list(range(8))
            or receipt["worker_container_id"] != worker_cid or receipt["pool_container_id"] != pool_cid
            or not re.fullmatch(r"[a-f0-9]{64}", receipt["raw_sha256"])):
        raise ValueError("formal B1 Store read evidence differs from the owned Worker and pool")


def record_trace(raw, output, model, worker_cid, pool_cid):
    with output.open("x", encoding="utf-8", newline="\n") as evidence:
        evidence.write(raw)
    receipt = cache_trace(raw, model)
    return receipt | dict(worker_container_id=worker_cid, pool_container_id=pool_cid,
                          raw_path=str(output), raw_sha256=sha256(output.read_bytes()).hexdigest())
