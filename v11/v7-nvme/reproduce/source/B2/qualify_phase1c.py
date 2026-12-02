"""Replay the closed Kimi TP8 1C bundle without contacting either service."""

import argparse
import json
from pathlib import Path
import re

from phase1c_transition import ROLES, STAGES, check_receipt
from qualify_phase1b import (
    FILES, FIXTURE, FIXTURE_SHA, check_cleanup, check_pin, check_route, file_receipt,
    read_json, require, verify_lmcache,
)


RANKS = {str(rank) for rank in range(8)}
FENCE_QUEUES = {
    "requests", "running", "waiting", "skipped_waiting", "finished_req_ids",
    "nixl._reqs_need_recv", "nixl._reqs_need_save", "nixl._reqs_need_send",
    "nixl._reqs_in_batch", "nixl._reqs_not_processed",
}
WORKER_QUEUES = {
    "_recving_transfers", "_recving_metadata", "_reqs_to_send", "_reqs_to_process",
    "consumer_notification_counts_by_req", "_handshake_futures", "_failed_recv_reqs",
    "_invalid_block_ids", "ready_requests",
}


def digest(value):
    return isinstance(value, str) and re.fullmatch(r"[0-9a-f]{64}", value)


def zero_counts(values, keys):
    return set(values) == keys and all(type(value) is int and value == 0 for value in values.values())


def positive_int(value):
    return type(value) is int and value > 0


def replay_ranks(role, stages):
    fenced, sleeping, ready, published, _ = stages
    require(zero_counts(fenced["pending"], FENCE_QUEUES), f"{role}: fence retained pending work")
    require(sleeping["started_ns"] <= sleeping["sleep_begin_ns"]
            <= sleeping["sleep_end_ns"] <= sleeping["finished_ns"], f"{role}: invalid native Sleep window")
    require(ready["started_ns"] <= ready["weight_map_ns"] <= ready["reload_begin_ns"]
            <= ready["kv_map_ns"] <= ready["kv_ready_ns"] <= ready["finished_ns"],
            f"{role}: invalid weight reload or KV remap order")

    old, new = sleeping["nixl"], ready["nixl"]
    require(set(old) == set(new) == RANKS and len({row["worker_pid"] for row in old.values()}) == 8,
            f"{role}: exactly eight original Workers required")
    compatibility = published["compatibility_hash"]
    require(digest(compatibility), f"{role}: invalid NIXL compatibility hash")
    pids = {}
    old_digests = []
    for rank in sorted(RANKS):
        before, after = old[rank], new[rank]
        for row, action in ((before, "detach"), (after, "attach")):
            require(type(row["rank"]) is int and row["rank"] == int(rank) and row["action"] == action
                    and row["engine_id"] == sleeping["engine_id"] and type(row["epoch"]) is int
                    and row["epoch"] == sleeping["epoch"] and positive_int(row["worker_pid"])
                    and positive_int(row["num_views"]) and positive_int(row["mapped_allocations"])
                    and row["mapped_allocations"] <= row["num_views"] and type(row["cross_layer"]) is bool
                    and len(row["sibling_objects"]) == (1 if role == "P" else 0)
                    and digest(row["view_sha256"]), f"{role} rank {rank}: invalid {action} identity or CUDA view")
        require(all(before[key] == after[key] for key in ("worker_pid", "num_views", "mapped_allocations",
                                                         "view_sha256", "cross_layer", "sibling_objects"))
                and zero_counts(before["pending"], WORKER_QUEUES)
                and type(after["request_epoch"]) is int and after["request_epoch"] == sleeping["epoch"],
                f"{role} rank {rank}: original Worker, NIXL layout, or request epoch differs")
        prior, current = before["old_metadata"], after["new_metadata"]
        require(prior["compatibility_hash"] == current["compatibility_hash"] == compatibility
                and digest(prior["agent_metadata_sha256"])
                and current["agent_metadata_sha256"] == published["payload_hashes"][rank],
                f"{role} rank {rank}: NIXL detach/attach/publication metadata differs")
        old_digests.append(prior["agent_metadata_sha256"])
        pids[rank] = before["worker_pid"]
    require(len(set(old_digests)) == 8 and not set(old_digests) & set(published["payload_hashes"].values()),
            f"{role}: publication did not replace all eight old agent digests")
    return pids


def replay_lmcache(sleeping, ready, pids):
    old, new = sleeping["lmcache"], ready["lmcache"]
    require(set(old) == set(new) == RANKS, "P: LMCache rebind requires eight Worker records")
    instances = set()
    for rank, pid in pids.items():
        before, after = old[rank], new[rank]
        require(all(before[key] == after[key] for key in ("pid", "process_start", "instance_id",
                                                         "view_signature", "groups"))
                and before["pid"] == pid and type(before["process_start"]) is str
                and before["process_start"].isdigit()
                and digest(before["view_signature"]) and before["groups"] == [[0, 16, 61]],
                f"P rank {rank}: LMCache process or frozen MLA geometry differs")
        require(before["asleep"] is True and before["bound"] is False
                and after["asleep"] is False and after["bound"] is True
                and all(type(row[key]) is int and row[key] == 0 for key in ("pending_stores", "pending_retrieves")
                        for row in (before, after)), f"P rank {rank}: LMCache rebind state or pending work differs")
        require(all(len(exports) == 61 and all(isinstance(item, str) and re.fullmatch(r"[0-9a-f]+", item)
                                              for item in exports)
                    for exports in (before["export_ids"], after["export_ids"]))
                and not set(before["export_ids"]) & set(after["export_ids"]),
                f"P rank {rank}: CUDA FD export generation did not rotate")
        instances.add(before["instance_id"])
    require(len(instances) == 8, "P: LMCache instance IDs are not distinct")


def replay_transition(root):
    ids = {role: f"{root.name}-{role}-K" for role in ROLES}
    files = {}
    stages = {role: [] for role in ROLES}
    for action, expected in STAGES:
        for role in ROLES:
            name = f"transition/{action}-{role}.json"
            path = root / name
            data = read_json(path)
            ack = check_receipt(data, role, ids, expected, 1)
            local = stages[role]
            require(type(ack["epoch"]) is int and all(positive_int(ack[k]) for k in ("started_ns", "finished_ns"))
                    and (not local or local[-1]["finished_ns"] <= ack["started_ns"]),
                    f"{role}: invalid same-node transition ordering at {expected}")
            local.append(ack)
            files[name] = file_receipt(path)
    pids = {role: replay_ranks(role, stages[role]) for role in ROLES}
    _, p_sleep, p_ready, p_publish, _ = stages["P"]
    _, d_sleep, d_ready, d_publish, _ = stages["D"]
    require(p_publish["compatibility_hash"] == d_publish["compatibility_hash"],
            "P/D NIXL compatibility hashes differ")
    replay_lmcache(p_sleep, p_ready, pids["P"])
    require(d_sleep["lmcache"] is None and d_ready["lmcache"] is None, "D: unexpected Host KV connector")
    return {"epoch": 1, "original_worker_pids": pids, "stages": stages, "files": files}


def check_sleep_vram(root, cold, p_stages):
    snapshot = read_json(root / "sleep-vram.json")
    require(set(snapshot) == {"before", "sleeping"} and all(set(rows) == set(ROLES) for rows in snapshot.values()),
            "Sleep VRAM requires both windows and both nodes")
    fenced, sleeping, ready, *_ = p_stages
    # Both GPU queries are bracketed by the P controller clock, including SSH to D.
    observations = (
        ("before", "before-sleep", cold[3], fenced["started_ns"]),
        ("sleeping", "sleeping", sleeping["finished_ns"], ready["started_ns"]),
    )
    uuid_pattern = r"GPU-[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}"
    all_cards = set()
    released = {}
    for role in ROLES:
        for key, label, lower, upper in observations:
            row = snapshot[key][role]
            used = row["memory_used_mib"]
            require(type(row["started_ns"]) is int and type(row["finished_ns"]) is int
                    and lower <= row["started_ns"] <= row["finished_ns"] <= upper,
                    f"{role}: {label} VRAM query is outside the P-clock observation interval")
            lines = (root / f"vram-{label}-{role}.txt").read_text().splitlines()
            pairs = [tuple(part.strip() for part in line.split(",", 1)) for line in lines]
            parsed = {uuid: int(value) for uuid, value in pairs}
            require(len(lines) == len(parsed) == 8 and parsed == used
                    and all(re.fullmatch(uuid_pattern, uuid) and type(value) is int and value >= 0
                            for uuid, value in used.items()), f"{role}: {label} VRAM raw receipt differs")
        before = snapshot["before"][role]["memory_used_mib"]
        after = snapshot["sleeping"][role]["memory_used_mib"]
        require(set(before) == set(after) and not set(before) & all_cards
                and all(after[uuid] < amount for uuid, amount in before.items()),
                f"{role}: Sleep VRAM did not fall on the same eight GPUs")
        all_cards.update(before)
        released[role] = {uuid: amount - after[uuid] for uuid, amount in before.items()}
    return dict(snapshot, released_mib=released)


def qualify(root, decode_run=None):
    require(re.fullmatch(r"PD-1C-\d{8}T\d{6}Z", root.name), "invalid Step 1C run identity")
    transition = replay_transition(root)
    result = {"phase": "1C", "run_id": root.name, "transition": transition, "transition_replay_passed": True}
    if decode_run is None:
        return dict(result, qualified=False, evidence_scope="transition receipts only")

    require((root / "controller-exit").read_text().strip() == "0", "Step 1C controller failed")
    pair = read_json(root / "phase1b-probe-pair.json")
    require(pair["run_id"] == root.name and pair["passed"] is True, "post-wake probe pair failed")
    cold, warm = pair["cold"], pair["warm"]
    fence, *_, resumed = transition["stages"]["P"]
    # Probe and transition monotonic timestamps are all from P for this comparison.
    require(cold[3] <= fence["started_ns"] <= resumed["finished_ns"] <= warm[2],
            "Cold commit and warm retrieve do not enclose the P Sleep transition")
    vram = check_sleep_vram(root, cold, transition["stages"]["P"])
    require(file_receipt(FIXTURE)["sha256"] == FIXTURE_SHA, "frozen Kimi probe fixture drifted")
    pin = check_pin(root, cold)
    native = verify_lmcache(root / "lmcache", cold, warm)
    require(native["cold"] == read_json(root / "cold/lmcache-verification.json"),
            "saved cold native result differs on replay")
    warm_saved = read_json(root / "warm/lmcache-verification.json")
    warm_source = Path(warm_saved["evidence_dir"])
    require(warm_source.name == "lmcache" and warm_source.parent.name == root.name,
            "saved warm native path does not match this run")
    require(native == dict(warm_saved, evidence_dir=native["evidence_dir"]),
            "saved warm native result differs on replay")

    sample = read_json(FIXTURE)
    route = [json.loads(line) for line in (root / "router.log").read_text().splitlines() if line.startswith("{")]
    prefill = (root / "worker-P.log").read_text(errors="replace")
    decode = (decode_run / "worker-D.log").read_text(errors="replace")
    routed = {label: check_route(root, label, bounds, sample, route, prefill, decode, phase="1C", expected_epoch=epoch)
              for label, bounds, epoch in (("cold", cold, 0), ("warm", warm, 1))}
    memory, release = check_cleanup(root, decode_run)
    p_names = [
        "controller-exit", "phase1b-probe-pair.json", "router.log", "worker-P.log", "worker-P-state.json",
        "lmcache-state.json", "lmcache/physical-pin.json", "window-begin-wall-ns", "window-end-wall-ns",
        "memory-P-1s.jsonl", "memory-P-audit.json", "memory-D-audit.json", "memory-both.json",
        "release-P.txt", "release-D.txt", "release-both.json", "sleep-vram.json",
        "vram-before-sleep-P.txt", "vram-before-sleep-D.txt", "vram-sleeping-P.txt", "vram-sleeping-D.txt",
    ] + [f"lmcache/{name}" for name, _ in FILES.values()]
    p_names += [f"{label}/{name}" for label in ("cold", "warm") for name in (
        "probe-request.json", "probe-response.json", "probe-receipt.json", "request-begin-monotonic-ns",
        "D-metrics-before.prom", "D-metrics-after.prom", "lmcache-verification.json",
    )]
    if pin.get("pool_gib") == 813:
        p_names += ["lmcache-plan.json", "lmcache-initial.prom", "lmcache-launch.log"]
    d_names = ["worker-D.log", "worker-D-state.json", "memory-D-1s.jsonl"]
    artifacts = {role: {"directory": str(bundle.resolve()),
                        "files": {name: file_receipt(bundle / name) for name in names}}
                 for role, bundle, names in (("P", root, p_names), ("D-staged", decode_run, d_names))}
    return dict(result, qualified=True, evidence_scope="closed Kimi TP8 P/D Step 1C probe",
                sleep_vram=vram, physical_pin=pin, native_host_kv=native, routed_nixl=routed,
                memory=memory, release=release,
                artifacts=artifacts)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("run", type=Path)
    scope = parser.add_mutually_exclusive_group(required=True)
    scope.add_argument("--decode-run", type=Path, help="P-local copy of D logs, state, and raw memory trace")
    scope.add_argument("--transition-only", action="store_true", help="replay ten transition receipts only")
    args = parser.parse_args()
    try:
        result = qualify(args.run, args.decode_run)
    except (KeyError, TypeError, ValueError, AssertionError, OSError, StopIteration, IndexError, AttributeError) as error:
        print(json.dumps({"phase": "1C", "run_id": args.run.name, "qualified": False, "error": str(error)}))
        return 1
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

