"""Recompute Step 1B from closed P and D evidence bundles, without contacting either service."""

import argparse
import hashlib
import json
import math
from pathlib import Path
import re
from types import SimpleNamespace

from audit_release import audit as audit_release
from phase1a_probe import metric
from phase1b_lmcache import POOL_BYTES, POOL_GIB, POOL_MODES, check_pool_receipt, full_registration
from phase1b_verify_lmcache import FILES, MODEL, verify as verify_lmcache
from qualify_phase1a import require
from sample_memory import LIMIT, audited_node, combined_audit


FIXTURE = Path(__file__).resolve().parent / "configs/fixtures/kimi-reference-probe.json"
FIXTURE_SHA = "d1954a790ffc9ef8e437da91f977ce6fff9c06fffe8da445029bfc9d5cab0b8d"
METRICS = {
    "rdma_bytes": ("vllm:nixl_bytes_transferred_sum", None),
    "transfers": ("vllm:nixl_bytes_transferred_count", None),
    "descriptors": ("vllm:nixl_num_descriptors_sum", None),
    "errors": ("vllm:nixl_num_failed_transfers_total", None),
    "external_kv_tokens": ("vllm:prompt_tokens_by_source_total", 'source="external_kv_transfer"'),
    "local_cache_tokens": ("vllm:prompt_tokens_by_source_total", 'source="local_cache_hit"'),
    "computed_tokens": ("vllm:prompt_tokens_by_source_total", 'source="computed"'),
}


def read_json(path):
    return json.loads(path.read_text(encoding="utf-8"))


def file_receipt(path):
    raw = path.read_bytes()
    return {"bytes": len(raw), "sha256": hashlib.sha256(raw).hexdigest()}


def check_pin(root, cold, *, pool_gib=None):
    plan_path = root / "lmcache-plan.json"
    has_plan = plan_path.is_file()
    plan = read_json(plan_path) if has_plan else {}
    configured = plan.get("pool_gib", POOL_GIB)
    expected = configured if pool_gib is None else pool_gib
    require(type(expected) is int and expected in POOL_MODES and type(configured) is int
            and configured == expected,
            "Host KV launch plan differs from the requested pool")
    if has_plan:
        require(plan["pool_bytes"] == expected << 30
                and ("pool_gib" not in plan or plan["expected_mode"] == POOL_MODES[expected]),
                "Host KV launch plan does not identify the selected capacity")
    record = check_pool_receipt(read_json(root / "lmcache/physical-pin.json"), expected,
                                legacy_384="pool_gib" not in plan)
    require(record["completed_ns"] < cold[2], "Host KV pool was not ready before the cold request")
    if expected == 813:
        with (root / "lmcache-initial.prom").open(encoding="utf-8") as initial:
            queryable = any(line.startswith("lmcache") for line in initial)
        warning = "pin_memory failed for chunk at ptr="
        with (root / "lmcache-launch.log").open(encoding="utf-8", errors="replace") as launch:
            failed = any(warning in line and f"size={expected << 30}; DMA performance may be degraded" in line
                         for line in launch)
        require(queryable and failed, "813 GiB requires a queryable server and the native registration failure log")
    return record

def check_route(root, label, bounds, sample, router, prefill, decode, *, phase="1B", expected_epoch=None):
    probe = root / label
    request_id, engine_id, begin, drained = bounds
    expected = sample["expected"]
    receipt = read_json(probe / "probe-receipt.json")
    request = read_json(probe / "probe-request.json")
    response = read_json(probe / "probe-response.json")
    require(request == {"request_id": request_id, "model": MODEL, "prompt": sample["input_tokens"],
                        "temperature": 0, "max_tokens": 16, "return_token_ids": True, "stream": False},
            f"{label}: frozen Kimi probe request differs")
    require(request_id == f"{root.name}-Kimi-560-{label}"
            and receipt["run_id"] == root.name and receipt["case"] == label
            and receipt["request_id"] == request_id and receipt["phase"] == phase and receipt["passed"] is True
            and int((probe / "request-begin-monotonic-ns").read_text()) == receipt["request_monotonic_ns"] == begin
            and begin <= receipt["response_monotonic_ns"] <= drained,
            f"{label}: timed probe receipt mismatch")
    choice, = response["choices"]
    actual = {"content": choice["text"], "token_ids": choice["token_ids"], "finish_reason": choice["finish_reason"],
              "prompt_tokens": response["usage"]["prompt_tokens"],
              "completion_tokens": response["usage"]["completion_tokens"]}
    require(actual == expected == receipt["actual"] == receipt["expected"], f"{label}: gold response mismatch")

    route = [row for row in router if row["request_id"] == request_id]
    require([row["event"] for row in route] == ["router_request", "prefill_transfer_ready", "decode_response"],
            f"{label}: missing or repeated routed events")
    start, ready, finish = route
    require(start["endpoint"] == "/v1/completions" and begin <= start["monotonic_ns"] <= drained
            and receipt["request_wall_ns"] <= start["wall_ns"] <= ready["wall_ns"] <= finish["wall_ns"]
            <= receipt["response_wall_ns"], f"{label}: router or HTTP clocks differ")
    if expected_epoch is not None:
        require(type(ready["remote_epoch"]) is int and ready["remote_epoch"] == expected_epoch,
                f"{label}: P transfer epoch differs")
    producer = root.name + "-P-K"
    require(ready["remote_engine_id"] == producer and ready["remote_request_id"] == engine_id
            and ready["prefill_response_id"] == finish["decode_response_id"] == response["id"]
            and f"NIXLConnector request_finished({engine_id})" in prefill,
            f"{label}: P engine request or corresponding D response mismatch")

    # 解码端须记录本轮请求的八组同 rank READ，Prometheus 再核对实际完成量。
    pattern = (
        r"Worker_TP(\d+)[^\n]*Remote agent " + re.escape(producer) +
        r" available, calling _read_blocks on remote rank (\d+) with remote block size (\d+) for req (\S+)"
    )
    reads = [tuple(map(int, item[:3])) for item in re.findall(pattern, decode) if item[3] == engine_id]
    require(len(reads) == 8 and {(local, peer) for local, peer, _ in reads} == {(i, i) for i in range(8)},
            f"{label}: incomplete or duplicate NIXL rank reads")
    block_size, = {size for _, _, size in reads}
    blocks, = ready["remote_block_ids"]
    require(block_size > 0 and bool(blocks) and all(type(block) is int and block >= 0 for block in blocks)
            and len(blocks) == len(set(blocks)), f"{label}: invalid P block receipt")

    before = (probe / "D-metrics-before.prom").read_text()
    after = (probe / "D-metrics-after.prom").read_text()
    delta = {name: metric(after, *field) - metric(before, *field) for name, field in METRICS.items()}
    require(delta == receipt["decode_metrics_delta"] and all(math.isfinite(value) for value in delta.values())
            and delta["transfers"] == 8 and min(delta["rdma_bytes"], delta["descriptors"]) > 0
            and delta["errors"] == delta["local_cache_tokens"] == 0
            and 512 <= delta["external_kv_tokens"] <= min(560, block_size * len(blocks))
            and 0 <= delta["computed_tokens"] <= block_size
            and delta["external_kv_tokens"] + delta["computed_tokens"] == 560,
            f"{label}: actual NIXL counts, errors, or no-fallback token attribution differ")
    return {"request_id": request_id, "prefill_engine_request_id": engine_id, "gold": actual,
            "p_block_size": block_size, "p_blocks": blocks, "d_metrics_delta": delta,
            "peer_transfer_ranks": [dict(decode=local, prefill=peer) for local, peer, _ in sorted(reads)],
            **({"remote_epoch": ready["remote_epoch"]} if expected_epoch is not None else {})}


def check_cleanup(root, decode_run):
    begin, end = [int((root / f"window-{edge}-wall-ns").read_text()) for edge in ("begin", "end")]
    require(0 < begin < end, "invalid memory sampling window")
    memory = combined_audit(SimpleNamespace(prefill=root / "memory-P-audit.json",
                                           decode=root / "memory-D-audit.json"))
    require(memory == read_json(root / "memory-both.json") and memory["run_id"] == root.name
            and memory["passed"] is True and memory["attribution_complete"] is True, "bilateral memory audit failed")
    for role, label, bundle, services in (
        ("P", "prefill", root, ["worker-K", "lmcache"]),
        ("D", "decode", decode_run, ["worker-K"]),
    ):
        report = memory[label]
        trace = bundle / f"memory-{role}-1s.jsonl"
        replay = audited_node(SimpleNamespace(trace=trace, window_begin_wall_ns=begin, window_end_wall_ns=end,
                                              require_service=services))
        # D 证据可归档到 P，本地归档路径与原始采样路径分别随证据保留。
        require(Path(report["trace"]).name == trace.name and Path(report["trace"]).parent.name == root.name,
                f"{role}: original memory trace path has mismatched identity")
        replay["trace"] = report["trace"]
        require(replay == report and report["passed"] is True and 0 <= report["host_peak_bytes"] <= LIMIT
                and set(report["services_observed"]) == set(services), f"{role}: raw memory replay failed")

    release = audit_release(root / "release-P.txt", root / "release-D.txt")
    require(release == read_json(root / "release-both.json") and release["passed"] is True
            and release["common_zero_seconds"] >= 60
            and min(release["selected"][role][0] for role in ("P", "D")) >= end, "16-card release replay failed")
    for path in (root / "worker-P-state.json", decode_run / "worker-D-state.json", root / "lmcache-state.json"):
        terminal = read_json(path)
        require(terminal["Status"] == "exited" and terminal["Running"] is False and terminal["OOMKilled"] is False
                and terminal["Pid"] == 0 and terminal["ExitCode"] in {0, 143} and not terminal["Error"],
                f"expected clean or SIGTERM exit in {path.name}")
    return memory, release


def qualify(root, decode_run, *, pool_gib=None):
    require(re.fullmatch(r"PD-1B-\d{8}T\d{6}Z", root.name)
            and (root / "controller-exit").read_text().strip() == "0", "run identity or controller exit failed")
    pair = read_json(root / "phase1b-probe-pair.json")
    require(pair["run_id"] == root.name and pair["passed"] is True, "probe pair failed")
    require(file_receipt(FIXTURE)["sha256"] == FIXTURE_SHA, "frozen Kimi probe fixture drifted")
    sample = read_json(FIXTURE)
    cold, warm = pair["cold"], pair["warm"]
    pin = check_pin(root, cold, pool_gib=pool_gib)
    native = verify_lmcache(root / "lmcache", cold, warm)
    require(native["cold"] == read_json(root / "cold/lmcache-verification.json"),
            "saved cold native result differs on replay")
    bundled = read_json(root / "warm/lmcache-verification.json")
    require(Path(bundled["evidence_dir"]).name == "lmcache"
            and Path(bundled["evidence_dir"]).parent.name == root.name, "warm native source path mismatch")
    bundled["evidence_dir"] = native["evidence_dir"]
    require(native == bundled, "saved warm native result differs on replay")

    router = [json.loads(line) for line in (root / "router.log").read_text().splitlines() if line.startswith("{")]
    prefill = (root / "worker-P.log").read_text(errors="replace")
    decode = (decode_run / "worker-D.log").read_text(errors="replace")
    routes = {label: check_route(root, label, bounds, sample, router, prefill, decode)
              for label, bounds in (("cold", cold), ("warm", warm))}
    memory, release = check_cleanup(root, decode_run)
    p_names = [
        "controller-exit", "phase1b-probe-pair.json", "router.log", "worker-P.log", "worker-P-state.json",
        "lmcache-state.json", "lmcache/physical-pin.json", "window-begin-wall-ns", "window-end-wall-ns",
        "memory-P-1s.jsonl", "memory-P-audit.json", "memory-D-audit.json", "memory-both.json",
        "release-P.txt", "release-D.txt", "release-both.json",
    ] + [f"lmcache/{name}" for name, _ in FILES.values()]
    if (root / "lmcache-plan.json").is_file():
        p_names.append("lmcache-plan.json")
    if pin.get("pool_gib") == 813:
        p_names.extend(("lmcache-initial.prom", "lmcache-launch.log"))
    p_names += [f"{label}/{name}" for label in ("cold", "warm") for name in (
        "probe-request.json", "probe-response.json", "probe-receipt.json", "request-begin-monotonic-ns",
        "D-metrics-before.prom", "D-metrics-after.prom", "lmcache-verification.json",
    )]
    d_names = ["worker-D.log", "worker-D-state.json", "memory-D-1s.jsonl"]
    artifacts = {role: {"directory": str(bundle.resolve()),
                        "files": {name: file_receipt(bundle / name) for name in names}}
                 for role, bundle, names in (("P", root, p_names), ("D-staged", decode_run, d_names))}
    return {"phase": "1B", "run_id": root.name, "qualified": True,
            "pool_gib": pin.get("pool_gib", POOL_GIB), "physical_pin": pin,
            "routed_nixl": routes, "native_host_kv": native, "memory": memory, "release": release,
            "artifacts": artifacts}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("run", type=Path)
    parser.add_argument("--decode-run", type=Path, required=True,
                        help="P-local copy of the D worker log/state and raw 1s memory trace")
    parser.add_argument("--pool-gib", type=int, choices=POOL_MODES,
                        help="expected pool size; otherwise use the captured plan")
    args = parser.parse_args()
    try:
        result = qualify(args.run, args.decode_run, pool_gib=args.pool_gib)
    except (KeyError, TypeError, ValueError, AssertionError, OSError, StopIteration, IndexError) as error:
        print(json.dumps({"phase": "1B", "run_id": args.run.name, "qualified": False, "error": str(error)}))
        return 1
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
