#!/usr/bin/env python3
"""Verify the Kimi TP8 Step 1B Host KV cold/warm pair from native LMCache events."""

import argparse
import json
from pathlib import Path
import re


MODEL = "/mnt/raid/models/Kimi-K2.6"
TOKENS = 512
CHUNKS = 2
RANKS = set(range(8))
FILES = {
    "lookup": ("lookup-completions.jsonl", "ns"),
    "groups": ("group-transfers.jsonl", "enqueued_ns"),
    "copies": ("transfer-completions.jsonl", "ns"),
    "commits": ("host-commits.jsonl", "ns"),
}


def require(condition, message):
    if not condition:
        raise ValueError(message)


def window(values):
    router_id, request_id, start, end = values
    require(re.fullmatch(r"[A-Za-z0-9_.-]{1,96}", router_id), "invalid router request ID")
    # 路由器保留 HTTP ID，vLLM completion 会添加 cmpl-、单 prompt 序号及随机后缀。
    engine_pattern = rf"cmpl-{re.escape(router_id)}(?:-0(?:-[0-9a-f]{{8}})?)?"
    require(request_id == router_id or re.fullmatch(engine_pattern, request_id),
            f"engine request ID {request_id!r} does not belong to router ID {router_id!r}")
    start, end = int(start), int(end)
    require(0 < start < end, "invalid P monotonic request window")
    return router_id, request_id, start, end


def record_sets(path, cold, warm):
    output = ({}, {})
    for kind, (filename, timestamp) in FILES.items():
        with (path / filename).open(encoding="utf-8") as stream:
            rows = [json.loads(line) for line in stream]
        for selected, (_, request_id, start, end) in zip(output, (cold, warm), strict=True):
            matches = []
            for row in rows:
                inside = start <= row[timestamp] <= end
                if kind != "commits":
                    # 提交事件没有请求 ID，必须用封闭窗口排除其他请求的传输。
                    ours = row["request_id"] == request_id
                    require(inside == ours, f"{filename}: unexpected ID or timestamp for {request_id}")
                if inside:
                    require(not row.get("error") and not row.get("failed"),
                            f"{filename}: failed event within {request_id}")
                    matches.append(row)
            selected[kind] = matches
    return output


def check_request(events, probe, warm):
    router_id, request_id, start, end = probe
    expected_devices = RANKS if warm else {0}
    expected_hit = TOKENS if warm else 0
    expected_event = "MP_RETRIEVE_END" if warm else "MP_STORE_END"
    expected_direction = "H2D" if warm else "D2H"
    lookup, = events["lookup"]
    require(lookup["model_name"] == MODEL and lookup["cache_salt"] == ""
            and lookup["requested_tokens"] == TOKENS and lookup["hit_tokens"] == expected_hit
            and lookup["l1_hit_tokens"] == expected_hit and lookup["l2_hit_tokens"] == 0
            and lookup["found_count"] == (CHUNKS if warm else 0) and not lookup["early_exit_reason"],
            f"{request_id}: unexpected LMCache lookup result")

    groups = {row["transfer_key"]: row for row in events["groups"]}
    copies = events["copies"]
    require(len(groups) == len(events["groups"]) == len(copies) == len(expected_devices)
            and {row["transfer_key"] for row in copies} == set(groups),
            f"{request_id}: missing or duplicate transfer groups/completions")
    devices = set()
    for completion in copies:
        key = completion["transfer_key"]
        transfer = groups[key]
        device = transfer["device"]
        devices.add(device)
        require(re.fullmatch(re.escape(request_id) + r"#\d+", key)
                and completion["event"] == expected_event and completion["num_tokens"] == TOKENS
                and completion["model_name"] == MODEL and completion.get("cache_salt", "") == ""
                and completion["device"] == f"cuda:{device}"
                and completion["retrieved_count" if warm else "stored_count"] == CHUNKS
                and transfer["direction"] == expected_direction and transfer["skip"] == 0
                and transfer["object_group"] == 0 and transfer["object_mask"] == [True, True]
                and 0 < transfer["host_bytes"] == completion["total_bytes"]
                and lookup["ns"] <= transfer["enqueued_ns"] <= completion["ns"],
                f"{request_id}: incomplete staged or completed copy {key}")
        group, = transfer["groups"]
        logical_block = group["logical_block"]
        ids = group["block_ids"]
        require(group["id"] == group["engine_group"] == 0 and group["layers"] == 61
                and 0 < logical_block and 256 % logical_block == 0
                and group["slots_per_block"] == logical_block
                and len(ids) == len(set(ids)) == TOKENS // logical_block
                and all(type(block_id) is int and block_id > 0 for block_id in ids),
                f"{request_id}: unexpected Kimi MLA layout or block coverage {key}")
    require(devices == expected_devices, f"{request_id}: wrong CUDA device set {sorted(devices)}")

    commits = events["commits"]
    keys = [key for row in commits for key in row["committed"]]
    if warm:
        require(not commits, f"{request_id}: warm verification window must not write Host KV")
    else:
        require(len(keys) == CHUNKS and len({key["chunk_hash_hex"] for key in keys}) == CHUNKS
                and len({key["kv_rank"] for key in keys}) == 1
                and all(key["model_name"] == MODEL and key["object_group_id"] == 0
                        and key["cache_salt"] == "" and re.fullmatch(r"[0-9a-f]{64}", key["chunk_hash_hex"])
                        for key in keys)
                and all(events["groups"][0]["enqueued_ns"] <= row["ns"] for row in commits),
                f"{request_id}: expected two committed keys from the single MLA writer")
    return {"router_request_id": router_id, "lmcache_request_id": request_id, "p_window_ns": [start, end],
            "lookup": lookup, "committed_keys": keys, "groups": events["groups"], "copies": copies}


def verify(path, cold, warm):
    cold, warm = window(cold), window(warm)
    require(cold[0] != warm[0] and cold[1] != warm[1] and cold[3] < warm[2],
            "cold and warm must be distinct, ordered, and nonoverlapping")
    cold_events, warm_events = record_sets(path, cold, warm)
    cold_receipt = check_request(cold_events, cold, False)
    warm_receipt = check_request(warm_events, warm, True)
    per_copy = cold_receipt["copies"][0]["total_bytes"]
    require(all(copy["total_bytes"] == per_copy for copy in warm_receipt["copies"]),
            "warm per-device bytes differ from the bytes committed by the MLA writer")
    return {"passed": True, "evidence_dir": str(path.resolve()), "bytes_per_copy": per_copy,
            "warm_total_copy_bytes": per_copy * len(RANKS), "cold": cold_receipt, "warm": warm_receipt}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("evidence_dir", type=Path)
    for phase in ("cold", "warm"):
        parser.add_argument(f"--{phase}", required=True, nargs=4,
                            metavar=("ROUTER_ID", "P_ENGINE_ID", "START_NS", "DRAINED_END_NS"))
    args = parser.parse_args()
    try:
        receipt = verify(args.evidence_dir, args.cold, args.warm)
    except (KeyError, TypeError, ValueError, OSError) as error:
        print(json.dumps({"passed": False, "error": str(error), "evidence_dir": str(args.evidence_dir)}))
        return 1
    print(json.dumps(receipt, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
