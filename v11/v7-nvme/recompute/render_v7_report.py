"""Read back accepted v7 runs and render the joint report for one Host KV capacity."""
import argparse
from collections import Counter, defaultdict
import csv
from datetime import datetime, timezone
from hashlib import sha256
import json
import math
import os
from pathlib import Path, PurePosixPath
import re
from statistics import median
from typing import NamedTuple

from v7_b1_store_trace import cache_trace
from v7_phase_a import (B1_PLAN_RE, B2_AGENTS_SHA256, B2_SEQUENCES, b2_handoff_identity, cuda_graph_enabled, lock_record,
                        read_b1_production_closure, read_b2_production_closure, verify_b2_for_b1,
                        verify_formal_b1_result, verify_formal_b2_result)


ROLES = {"P": os.environ.get("SLLM_PREFILL_HOST", "prefill-node"),
         "D": os.environ.get("SLLM_DECODE_HOST", "decode-node")}
PREFILL_RUNS = Path(os.environ.get("SLLM_PREFILL_RUNS", "/archive/volume2/pd-1p1d-baselines/runs"))
DECODE_RUNS = PurePosixPath(os.environ.get("SLLM_DECODE_RUNS", "/archive/volume1/pd-1p1d-baselines/runs"))
HOST_MEMORY = {"P": "prefill", "D": "decode"}
NAMES = {"K": "Kimi-K2.6", "G": "GLM-5.3", "D": "DeepSeek-V4-Pro"}
STAGES = ("CLOSURE", *B2_SEQUENCES)
GIB = 1 << 30
SECOND = 10**9
CLOCK_TOLERANCE_NS = 50_000_000
MEMORY_PHASES = {"standby": "待命期", "recovery": "恢复期", "service": "服务期"}
HOST_FIELDS = ("AnonPages", "SUnreclaim", "PageTables", "Shmem", "Cached", "Active(file)", "Inactive(file)")
GROUP_FIELDS = ("current_bytes", "anon_plus_shmem_bytes", "file_minus_shmem_bytes")
REPORT_NAME = "FINAL-1P1D-S1S2S3-SUMMARY.md"
S1_REPORT_NAME = "FINAL-1P1D-S1-SUMMARY.md"
CHART_NAME = "b1-b2-switch-sequences.png"
STANDBY_CSV = "pre-launch-standby.csv"
RECOVERY_CSV = "recovery-breakdown.csv"
CONFIG_SECTION = "## 表 E1 · 锁定配置与实测并发"
DIRECT_CONFIG_SECTION = "## 表 E1 · 实际派发配置"
NVME_COMPARE_SECTION = "## 同段位对照"
DIRECT_RECEIPT = "v7-direct-s1-receipt"
DIRECT_QUALIFICATION = "direct-s1"
DIRECT_SERIES_RECEIPT = "v7-direct-series-receipt"
NVME_SERIES_RECEIPT = "v7-nvme-series-receipt"
CHART_ALT = "首段冷启与逐段切换"
STAGE_FIELDS = ("worker_start_to_ready_s", "weights_s", "weights_rank_max_s", "checkpoint_reload_s",
                "gpu_memory_probe_s", "gpu_memory_probe_rank_max_s", "gpu_memory_probe_mode",
                "gpu_memory_probe_error", "gpu_kv_alloc_s", "gpu_kv_alloc_rank_max_s", "kv_registration_s",
                "graph_capture_s", "graph_capture_after_first_response_s")
COMMON_ENGINE_FIELDS = ("tensor_parallel_size", "data_parallel_size", "pipeline_parallel_size",
                        "enable_expert_parallel", "gpu_memory_utilization", "max_model_len", "max_num_seqs",
                        "max_num_batched_tokens", "enable_prefix_caching", "enforce_eager", "compilation_config",
                        "dtype", "kv_cache_dtype", "block_size", "reasoning_parser", "tool_call_parser",
                        "enable_auto_tool_choice", "speculative_config")


def require(condition, message):
    if not condition:
        raise ValueError(message)


def formal_sequences(scope, capacity):
    if scope is None or (scope in ("direct-series", "nvme-series") and capacity == 813):
        return tuple(B2_SEQUENCES)
    require(scope == "s1-first" and capacity == 813, "invalid formal report scope")
    return ("S1",)


def file_ref(path, role="P", *, source=None, expected=None):
    before = path.stat()
    digest = sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1 << 20), b""):
            digest.update(block)
    pin = digest.hexdigest()
    after = path.stat()
    require((before.st_size, before.st_mtime_ns) == (after.st_size, after.st_mtime_ns)
            and (expected is None or expected == pin), f"evidence changed or digest differs: {path.name}")
    return dict(host=ROLES[role], path=str(source or path), bytes=before.st_size, sha256=pin)


def read(path, pin=None):
    raw = path.read_bytes()
    require(pin is None or sha256(raw).hexdigest() == pin, f"receipt digest differs: {path.name}")
    return json.loads(raw)


def elapsed(start, end):
    require(type(start) is int and type(end) is int and 0 < start <= end, "invalid native timing endpoints")
    return (end - start) / SECOND


def clock_metrics(activation, probe):
    dispatch, drained, begin, ready = (activation[key] for key in (
        "dispatch_ns", "router_drained_ns", "target_begin_ns", "route_ready_ns"))
    sent, finished = (probe[key] for key in ("request_monotonic_ns", "response_monotonic_ns"))
    gate = activation["release_wait_ns"]
    require(0 < dispatch <= drained <= begin <= ready <= sent <= finished and 0 <= gate <= begin - drained,
            "P controller switch and response clocks are misordered")
    total = elapsed(dispatch, finished)
    return dict(total_s=total, net_s=total, release_wait_s=0, old_gpu_release_gate_s=gate / SECOND,
                route_ready_s=elapsed(dispatch, ready), serve_to_correct_response_s=elapsed(ready, finished),
                request_s=elapsed(sent, finished))


def setup(root, baseline, result):
    starts = read(root / "services-start.json")
    clock = read(root / "services-setup-clock.json")
    require((clock["clock"], clock["role"]) == ("CLOCK_MONOTONIC", "P"), "invalid preparation clock")
    durations = {"wall_s": elapsed(clock["begin_ns"], clock["end_ns"]), "ready_monotonic_ns": clock["end_ns"]}
    capacity = result.get("host_kv_capacity_gib", 813)
    require(capacity in (813, 384), "unexpected Host KV pool capacity")
    required = {"P": ["lmcache", "store"], "D": ["store"]} if baseline == "B1" else {"P": ["lmcache"], "D": []}
    for role, names in required.items():
        sidecars = starts[role]["services"]
        require(starts[role]["ok"] is True and set(sidecars) == set(names), "formal sidecar set differs")
        previous = clock["begin_ns"] if role == "P" else 1
        for name in names:
            row = sidecars[name]
            pool_gib, identity = ((capacity, result["host_kv_pool_container_id"]) if name == "lmcache" else
                                  (864, result["store_pool_container_ids"][role]))
            begin, end = row["started_ns"], row["ready_ns"]
            require(row["pool_gib"] == pool_gib and row["container_id"] == identity and previous <= begin
                    and (role == "D" or end <= clock["end_ns"]), "sidecar clock or pool identity differs")
            durations[f"{role}_{name}_s"] = elapsed(begin, end)
            previous = end
    pin = read(root / "lmcache/physical-pin.json")
    require(pin["pool_gib"] == capacity and pin["mode"] == starts["P"]["services"]["lmcache"]["pin_mode"]
            and pin["registered_pinned_bytes"] == result["memory"]["host_kv_registered_pinned_bytes"]["P"],
            "LMCache pool mode or pinned bytes differ from the startup and memory receipts")
    if capacity == 384:
        require(pin["mode"] == "cuda_pinned" and pin["registered_pinned_bytes"] == capacity * GIB
                and result["memory"]["host_kv_registered_pinned_bytes"]["D"] == 0,
                "384 GiB equal-KV data requires a fully pinned Prefill Host KV pool and no Decode pool")
    durations["host_kv_registered_pinned_bytes"] = pin["registered_pinned_bytes"]
    durations["host_kv_pin_status"] = pin["mode"]
    durations["kv_l3"] = dict(status=None, evidence=None)
    status = root / "sidecars/lmcache-status.json"
    if starts["P"]["services"]["lmcache"].get("status_path") == "sidecars/lmcache-status.json" and status.is_file():
        ref = file_ref(status)
        durations["kv_l3"]["evidence"] = ref
        try:
            body = read(status, ref["sha256"])
        except ValueError:
            body = None
        manager = body.get("storage_manager") if isinstance(body, dict) else None
        if (isinstance(manager, dict) and type(manager.get("num_l2_adapters")) is int
                and manager["num_l2_adapters"] == 0 and manager.get("l2_adapters") == []):
            durations["kv_l3"]["status"] = "not_connected"
    return durations


class MemorySlot(NamedTuple):
    wall_ns: int
    used_bytes: int
    begin_wall_ns: int | None
    end_wall_ns: int | None
    begin_monotonic_ns: int | None
    end_monotonic_ns: int | None
    fields: tuple
    containers: tuple = ()


def memory_samples(path, ledger, source=None):
    """Hash and parse each raw trace once. Keep host fields and timestamps per slot."""
    slots, digest, size = {}, sha256(), 0
    before = path.stat()
    with path.open("rb") as stream:
        first = next(stream)
        digest.update(first)
        size += len(first)
        identity = json.loads(first)
        require(identity["run_id"] == ledger["run_id"] and identity["role"] == ledger["role"]
                and identity["start_wall_ns"] == ledger["start_wall_ns"], "raw memory trace identity differs")
        peak_found, last = False, None
        for line in stream:
            digest.update(line)
            size += len(line)
            row = last = json.loads(line)
            if row["kind"] != "sample" or not ledger["window_begin_wall_ns"] <= row["host_wall_ns"] <= ledger["window_end_wall_ns"]:
                continue
            slot, stamp, host = (row[k] for k in ("slot_wall_ns", "host_wall_ns", "host_bytes"))
            require(slot not in slots and slot == identity["start_wall_ns"] + row["tick"] * SECOND
                    and not row["errors"], "raw 1 Hz slot is duplicate, invalid, or incomplete")
            slots[slot] = MemorySlot(stamp, host["MemTotal"] - host["MemAvailable"], row.get("begin_wall_ns"),
                                     row.get("end_wall_ns"), row.get("begin_monotonic_ns"), row.get("end_monotonic_ns"),
                                     tuple(host.get(key) for key in HOST_FIELDS),
                                     tuple((c["service"], c["current_bytes"]) for c in row.get("containers", ())
                                           if not c.get("exited")))
            peak_found |= row == ledger["host_peak"]
    require(peak_found and len(slots) == ledger["in_window_samples"] and
            max(row.used_bytes for row in slots.values()) == ledger["host_peak_bytes"], "raw memory samples differ from the accepted audit")
    after = path.stat()
    require(size == before.st_size == after.st_size and before.st_mtime_ns == after.st_mtime_ns,
            "raw memory trace changed while reading")
    ref = dict(host=ROLES[ledger["role"]], path=str(source or path), bytes=size, sha256=digest.hexdigest())
    clocks = memory_clock_bounds(identity, last, ledger, slots)
    return slots, ref, clocks


def memory_clock_bounds(start, stop, ledger, slots):
    if not (stop and start.get("kind") == "start" and stop.get("kind") == "stop" and start.get("period_ns") == SECOND
            and ledger.get("synchronized_start_end") is True):
        return None
    clocks = (start.get("clock"), stop.get("clock"))
    if clocks != (ledger.get("clock_start"), ledger.get("clock_end")):
        return None
    for clock in clocks:
        if not (clock and clock.get("chrony_tracking", "").endswith(",Normal")
                and type(clock.get("clock_offset_seconds")) in (int, float)
                and abs(clock["clock_offset_seconds"]) * SECOND < CLOCK_TOLERANCE_NS
                and type(clock.get("wall_ns")) is int):
            return None
    offsets = []
    previous = None
    for _, row in sorted(slots.items()):
        if (any(type(t) is not int for t in (row.begin_wall_ns, row.end_wall_ns,
                                             row.begin_monotonic_ns, row.end_monotonic_ns))
                or not clocks[0]["wall_ns"] <= row.begin_wall_ns <= row.wall_ns <= row.end_wall_ns <= clocks[1]["wall_ns"]
                or not 0 < row.begin_monotonic_ns < row.end_monotonic_ns
                or previous and (previous.end_wall_ns > row.begin_wall_ns
                                 or previous.end_monotonic_ns > row.begin_monotonic_ns)):
            return None
        offsets.extend((row.begin_wall_ns - row.begin_monotonic_ns, row.end_wall_ns - row.end_monotonic_ns))
        previous = row
    span = max(offsets) - min(offsets)
    if span >= CLOCK_TOLERANCE_NS:
        return None
    return dict(start_wall_ns=start["start_wall_ns"], period_ns=SECOND, start=clocks[0], stop=clocks[1],
                wall_minus_monotonic_span_ns=span, wall_minus_monotonic_bounds_ns=[min(offsets), max(offsets)])


def memory_phase_windows(setup_result, endpoints):
    ready = setup_result["ready_monotonic_ns"]
    windows = dict(standby=[dict(segment=None, begin_monotonic_ns=ready, end_monotonic_ns=endpoints[0][0])],
                   recovery=[], service=[])
    for segment, (dispatch, route_ready, first_gold) in enumerate(endpoints):
        require(0 < ready <= dispatch <= route_ready <= first_gold, "P memory phase windows overlap or are misordered")
        for phase, begin, end in (("recovery", dispatch, route_ready), ("service", route_ready, first_gold)):
            windows[phase].append(dict(segment=segment, begin_monotonic_ns=begin, end_monotonic_ns=end))
        ready = first_gold
    return windows


def phase_peak(slot, row):
    return dict(slot_wall_ns=slot, sample_wall_ns=row.wall_ns, used_bytes=row.used_bytes,
                begin_wall_ns=row.begin_wall_ns, end_wall_ns=row.end_wall_ns,
                begin_monotonic_ns=row.begin_monotonic_ns, end_monotonic_ns=row.end_monotonic_ns,
                fields=dict(zip(HOST_FIELDS, row.fields, strict=True)))


def memory_phase_peaks(windows, slots, clocks):
    p, d = slots["P"], slots.get("D", {})
    alignment, guard = None, None
    if clocks.get("P") and clocks.get("D") and clocks["P"]["start_wall_ns"] == clocks["D"]["start_wall_ns"]:
        guard = 2 * CLOCK_TOLERANCE_NS + sum(clock["wall_minus_monotonic_span_ns"] for clock in clocks.values())
        alignment = dict(period_ns=SECOND, guard_ns=guard, clocks=clocks)
    phases = {}
    for name, intervals in windows.items():
        peaks, pair_peak = {"P": None, "D": None}, None
        counts, boundaries = {"P": 0, "D": 0 if guard is not None else None, "paired": 0 if guard is not None else None}, []
        for window in intervals:
            begin, end = window["begin_monotonic_ns"], window["end_monotonic_ns"]
            eligible = {slot: row for slot, row in p.items()
                        if type(row.begin_monotonic_ns) is int and type(row.end_monotonic_ns) is int
                        and begin <= row.begin_monotonic_ns < row.end_monotonic_ns <= end}
            envelope = None
            if guard is not None and eligible:
                first, last = eligible[min(eligible)], eligible[max(eligible)]
                envelope = [first.begin_wall_ns, last.end_wall_ns]
            paired = 0
            for slot, row in eligible.items():
                if peaks["P"] is None or row.used_bytes > peaks["P"]["used_bytes"]:
                    peaks["P"] = phase_peak(slot, row) | {"segment": window["segment"]}
                other = d.get(slot)
                if (envelope is None or other is None or other.begin_wall_ns - guard < envelope[0]
                        or other.end_wall_ns + guard > envelope[1] or abs(row.wall_ns - other.wall_ns) + guard >= SECOND):
                    continue
                paired += 1
                decode_peak = phase_peak(slot, other)
                if peaks["D"] is None or other.used_bytes > peaks["D"]["used_bytes"]:
                    peaks["D"] = decode_peak | {"segment": window["segment"]}
                total = row.used_bytes + other.used_bytes
                if pair_peak is None or total > pair_peak["used_bytes"]:
                    pair_peak = dict(slot_wall_ns=slot, segment=window["segment"], used_bytes=total,
                                     host_sample_wall_delta_ns=abs(row.wall_ns - other.wall_ns),
                                     nodes={"P": phase_peak(slot, row), "D": decode_peak})
            counts["P"] += len(eligible)
            if guard is not None:
                counts["D"] += paired
                counts["paired"] += paired
            boundaries.append(window | dict(p_wall_envelope_ns=envelope, p_samples=len(eligible),
                                             paired_samples=paired if guard is not None else None))
        phases[name] = dict(windows=boundaries, complete_samples=counts, node_peaks=peaks, cluster_peak=pair_peak)
    return dict(boundary_clock="P CLOCK_MONOTONIC", alignment=alignment, phases=phases)


def standby_resources(transition, slots, clocks, role):
    begin, end = transition["release_begin_ns"], transition["target_begin_ns"]
    if role == "P":
        samples = (row for row in slots["P"].values()
                   if type(row.begin_monotonic_ns) is int and type(row.end_monotonic_ns) is int
                   and begin <= row.begin_monotonic_ns < row.end_monotonic_ns <= end)
    elif clocks.get("P") and clocks.get("D") and clocks["P"]["start_wall_ns"] == clocks["D"]["start_wall_ns"]:
        low, high = clocks["P"]["wall_minus_monotonic_bounds_ns"]
        guard = 2 * CLOCK_TOLERANCE_NS
        samples = (row for row in slots["D"].values()
                   if begin + high + guard <= row.begin_wall_ns < row.end_wall_ns <= end + low - guard)
    else:
        samples = ()
    used = max(samples, key=lambda row: row.wall_ns, default=None)
    hbm = transition["hbm"].get(role, {})
    workers = [service.removeprefix("worker-") for service, _ in used.containers
               if service.startswith("worker-")] if used else None
    expected = set(transition["expected_sleeping"])
    return dict(
        ram_sample_wall_ns=used.wall_ns if used else None, host_used_bytes=used.used_bytes if used else None,
        lmcache_current_bytes=sum(size for service, size in used.containers if service == "lmcache") if used else None,
        store_current_bytes=sum(size for service, size in used.containers if service == "store") if used else None,
        worker_current_bytes=sum(size for service, size in used.containers if service.startswith("worker-")) if used else None,
        **{f"worker_{model}_current_bytes": (
           sum(size for service, size in used.containers if service == f"worker-{model}") if used else None)
           for model in NAMES},
        live_workers=len(workers) if workers is not None else None,
        sleeping_workers=len(expected) if workers is not None and len(workers) == len(expected)
        and set(workers) == expected else None,
        hbm_mib=sum(hbm["memory_used_mib"].values()) if hbm else None,
        hbm_started_p_ns=hbm.get("started_ns"), hbm_finished_p_ns=hbm.get("finished_ns"))


def memory_ledger(root, result, decode_root, windows, standby=()):
    ledger = read(root / "memory-both.json")
    require(ledger == result["memory"] and ledger["passed"] is True and ledger["attribution_complete"] is True,
            "combined 1 Hz memory receipt is not the accepted audit")
    nodes, traces, slots, clocks = {}, {}, {}, {}
    for role, name in HOST_MEMORY.items():
        node = ledger[name]
        peak, minimum = node["host_peak"], node["min_available_bytes"]
        host = peak["host_bytes"]
        require(node["role"] == role and node["run_id"] == root.name and node["passed"] is True
                and node["attribution_complete"] is True and node["window_complete"] is True
                and node["min_available_limit_bytes"] == 50 * GIB <= minimum
                and node["min_available_sample"]["host_bytes"]["MemAvailable"] == minimum
                and node["host_peak_bytes"] == host["MemTotal"] - host["MemAvailable"] and not peak["errors"],
                "host peak or live 50 GiB floor differs from the accepted audit")
        containers = [{"service": row["service"], **{key: row[key] for key in GROUP_FIELDS}}
                      for row in peak["containers"] if not row.get("exited")]
        nodes[role] = dict(used_bytes=node["host_peak_bytes"], min_available_bytes=minimum,
                           peak_wall_ns=peak["host_wall_ns"], samples=node["in_window_samples"],
                           fields={key: host[key] for key in HOST_FIELDS}, containers=containers)
        source = Path(node["trace"])
        require(source.is_absolute() and source.parent.name == root.name and source.name == f"memory-{role}-1s.jsonl",
                "native memory trace path does not belong to this run")
        local = root / source.name if role == "P" else decode_root / root.name / source.name if decode_root else None
        traces[role] = dict(host=ROLES[role], path=str(source), bytes=None, sha256=None)
        if local is not None:
            slots[role], traces[role], clocks[role] = memory_samples(local, node, source)
    cluster = None
    if set(slots) == set(ROLES):
        common = sorted(slots["P"].keys() & slots["D"].keys())
        require(bool(common), "P/D memory trace has no common 1 Hz slots")
        stamp = max(common, key=lambda s: sum(slots[r][s].used_bytes for r in ROLES))
        cluster = dict(slot_wall_ns=stamp, used_bytes=sum(slots[r][stamp].used_bytes for r in ROLES), samples=len(common),
                       sample_wall_ns={role: slots[role][stamp].wall_ns for role in ROLES})
    return dict(nodes=nodes, raw_traces=traces, cluster_peak=cluster,
                by_phase=memory_phase_peaks(windows, slots, clocks),
                standby_samples=[dict(sequence=result["sequence"], run_id=root.name, segment=step["segment"],
                                      baseline=result["baseline"], old_model=step["old_model"], model=step["model"], role=role,
                                      target_begin_ns=step["target_begin_ns"], evidence=step["evidence"],
                                      **standby_resources(step, slots, clocks, role))
                                 for step in standby for role in ROLES],
                host_kv_registered_pinned_bytes=ledger["host_kv_registered_pinned_bytes"],
                weight_store_registered_pinned_bytes=ledger.get("weight_store_registered_pinned_bytes"),
                within_1750_gib_per_host=all(row["used_bytes"] <= 1750 * GIB for row in nodes.values()))


def disk_ledger(root, result, plans, readback=None):
    entry = result.get("disk_ledger")
    collected = None
    if entry is None:
        if readback is None:
            require(result["baseline"] == "B2" or result.get("qualification") == DIRECT_QUALIFICATION,
                    "missing B1 run-time disk ledger")
            return None
        require(result["baseline"] == "B2", "only B2 supports a retrospective disk ledger")
        path, record = readback
        release_end = max(node["after"]["wall_ns"] for node in result["release"]["nodes"].values())
        require(record["schema"] == "v7-b2-disk-readback" and record["run_id"] == root.name
                and record["result_sha256"] == sha256((root / "result.json").read_bytes()).hexdigest()
                and release_end <= record["started_wall_ns"] <= record["collected_wall_ns"],
                "B2 disk readback is unrelated or was not collected after release")
        raw, evidence = record["roles"], file_ref(path)
        collected = record["collected_wall_ns"]
    else:
        require(readback is None, "a retrospective disk ledger cannot replace a run-time receipt")
        raw = lock_record(root, entry)
        evidence = file_ref(root / entry["path"], expected=entry["sha256"])
    require(set(raw) == set(ROLES), "disk ledger omits one host")
    rows = {}
    for role, node in raw.items():
        require(node["role"] == role and node["ok"] is True
                and node["inputs"] == [dict(run_id=root.name, plan_sha256=plans[role]["sha256"])]
                and set(node["paths"]) == {"checkpoint", "store", "jit"}
                and node["images"] and all("inspect_error" not in image for image in node["images"]),
                "disk ledger is not tied to the archived run plans and images")
        rows[role] = dict(docker_root=node["docker_root"], paths=node["paths"], images=node["images"])
    return dict(evidence=evidence, roles=rows, collected_wall_ns=collected,
                timing_basis="post_release" if collected is not None else "in_run")


def resolve_worker_path(source, root, decode_root, role, model, index, filename):
    suffix = Path(root.name) / model / "output" / f"{index:02d}" / filename
    require(source.is_absolute() and source.parts[-len(suffix.parts):] == suffix.parts,
            "Worker trace was not issued by the selected segment")
    if role == "P":
        return root.parent / suffix
    return decode_root / suffix if decode_root is not None else None


def audit_segments(root, result, plans, decode_root):
    steps = plans["P"]["steps"]
    require(len(steps) == len(result["segments"]), "plan and result have different segment counts")
    rows, archive, endpoints = [], [], []
    for index, (step, native) in enumerate(zip(steps, result["segments"], strict=True)):
        code, mode = native["model"], native["action"]
        place = root / f"{index:02d}-{code}"
        proof = native["formal_evidence"]
        require(all(native[key] == value for key, value in step.items()) and read(place / "segment-result.json") == native,
                "the exact segment result does not match both the plan and the round receipt")
        activation, probe = (read(place / name) for name in ("transition/activation.json", "probe/probe.json"))
        require((activation["target"], activation["previous"], activation["mode"]) == (code, native["old_model"], mode)
                and (probe["request_id"], probe["response_id"], probe["gold"]) ==
                (proof["request_id"], proof["response_id"], native["gold"]), "segment activation or request identity differs")
        timing = clock_metrics(activation, probe)
        require(timing == native["timing"], "archived switch duration differs from native clocks")
        endpoints.append((activation["dispatch_ns"], activation["route_ready_ns"], probe["response_monotonic_ns"]))
        raw = {name: file_ref(place / name) for name in (
            "segment-result.json", "transition/activation.json", "probe/probe.json", "probe/request.json",
            "probe/response.json", "probe/D-metrics-before.prom", "probe/D-metrics-after.prom", "request-route.json",
            "decode-read-ranks.json", "host-kv.json")}
        if native["old_model"]:
            raw["cross-model-namespace.json"] = file_ref(place / "cross-model-namespace.json")
        if mode == "load_safetensors_cold":
            cold = read(place / "cold-admission.json")
            require(cold["status"] == "pass" and cold["condition"] == "cold"
                    and all(cold[r]["run_id"] == root.name and cold[r]["segment"] == index + 1 for r in ROLES),
                    "SafeTensors cold admission is missing for either role")
            raw["cold-admission.json"] = file_ref(place / "cold-admission.json")
        old = native["old_model"]
        row = dict(run_id=root.name, baseline=result["baseline"], sequence=result["sequence"], segment=index,
                   model=code, old_model=old, action=mode, gold=native["gold"], request_id=proof["request_id"],
                   host_hit_tokens=proof["host_hit_tokens"], d_external_tokens=proof["d_external_tokens"],
                   d_local_cache_tokens=proof["d_local_cache_tokens"], d_computed_tokens=proof["d_computed_tokens"],
                   rdma_bytes=proof["rdma_bytes"], **timing)
        row.update(target_begin_ns=activation["target_begin_ns"], first_correct_ns=probe["response_monotonic_ns"])
        stop = None
        if old:
            if result["baseline"] == "B1":
                stoppage = place / "transition/old-stop.json"
                stop = read(stoppage)
                raw["transition/old-stop.json"] = file_ref(stoppage)
            else:
                for evidence in sorted((place / "transition/old").glob("*.json")):
                    raw[f"transition/old/{evidence.name}"] = file_ref(evidence)
        attribution = native.get("release_attribution") or {}
        for field in ("human_observation_s", "necessary_recovery_observed_s", "remaining_unattributed_s"):
            row[field] = attribution.get(field, timing["release_wait_s"] if field == "human_observation_s" else None)
        worker_start = None
        if mode != "wake_checkpoint_same_worker":
            startup = place / "transition/target-start.json"
            raw["transition/target-start.json"] = file_ref(startup)
            worker_start = read(startup)
        for role in ROLES:
            row[f"{role}_checkpoint_resident_ratio"] = (
                cold[role].get("resident_ratio") if mode == "load_safetensors_cold" else None)
            row[f"{role}_checkpoint_physical_read_bytes"] = native["role_stage_timing"][role].get(
                "checkpoint_physical_read_bytes")
            stop_seconds = None
            if stop:
                ack = stop[role]["receipt"]
                require(stop[role]["ok"] is True and ack["engine_id"] == f"{root.name}-{role}-{old}"
                        and ack["exit_code"] == 0 and ack["gone"] is True,
                        "old Worker stop lacks the correct successful exit")
                stop_seconds = elapsed(ack["started_ns"], ack["finished_ns"])
            row[f"{role}_old_worker_stop_s"] = stop_seconds
            for field in STAGE_FIELDS:
                value = native["role_stage_timing"][role].get(field)
                if field.endswith("_s") and value is not None:
                    require(math.isfinite(value) and value >= 0, f"invalid {role} stage duration: {field}")
                row[f"{role}_{field}"] = value
            store = (native.get("store") or {}).get(role)
            for field in ("cache_state", "paths", "hit_paths", "missed_paths", "hit_bytes", "file_read_bytes"):
                row[f"{role}_store_{field}"] = store[field] if store else None
            row.update({f"{role}_jit_before_bytes": None, f"{role}_jit_at_ready_bytes": None,
                        f"{role}_jit_native_hit_rate": None})
            if worker_start:
                ack = worker_start[role]["receipt"]
                require(worker_start[role]["ok"] is True and ack["engine_id"] == f"{root.name}-{role}-{code}",
                        "raw Worker startup identity differs")
                worker_dir = Path(ack["cold_timing_directory"]).parent
                for key, filename in (("launch", "launch.json"), ("worker", "worker.json"),
                                      ("jit_before", "jit-cache-before-start.json"),
                                      ("jit_at_ready", "jit-cache-at-ready.json")):
                    source = worker_dir / filename
                    recovered = resolve_worker_path(source, root, decode_root, role, code, index, filename)
                    if recovered and recovered.is_file():
                        raw[f"{role}_{key}"] = file_ref(recovered, role, source=source)
                        if key.startswith("jit_"):
                            row[f"{role}_{key}_bytes"] = read(recovered)["total_bytes"]
                        elif key == "worker":
                            worker = read(recovered, raw[f"{role}_{key}"]["sha256"])
                            collection = "store_workers" if mode == "start_store_new_worker" else "workers"
                            intended = plans[role][collection][code]
                            require((worker["role"], worker["model"], worker["image_id"]) ==
                                    (role, code, intended["image_id"])
                                    and all(worker["engine"].get(field) == intended["engine"].get(field)
                                            for field in ("enforce_eager", "compilation_config", "kv_transfer_config",
                                                          "gpu_memory_utilization", "max_model_len", "max_num_batched_tokens")),
                                    "raw Worker Graph, transport or capacity configuration differs from the accepted plan")
                    else:
                        raw[f"{role}_{key}"] = dict(host=ROLES[role], path=str(source), bytes=None, sha256=None)
            else:
                name = f"transition/target/restore-{role}.json"
                raw[name] = file_ref(place / name)
            if store:
                source = Path(store["raw_path"])
                path = resolve_worker_path(source, root, decode_root, role, code, index, "store-start.log")
                raw[f"{role}_store_trace"] = dict(host=ROLES[role], path=str(source), bytes=None, sha256=store["raw_sha256"])
                if path is not None:
                    ref = file_ref(path, role, source=source, expected=store["raw_sha256"])
                    require(source.name == path.name and all(store[key] == value for key, value in
                            cache_trace(path.read_text(encoding="utf-8"), code).items()),
                            "native Store lookup, read and staging disagree with the accepted summary")
                    raw[f"{role}_store_trace"] = ref
        archive.append(dict(segment=index, model=code, **raw))
        rows.append(row)
    return rows, archive, endpoints


def standby_transitions(root, rows):
    seen, transitions = set(), []
    for row in rows:
        step = row["segment"]
        if step:
            directory = root / f"{step:02d}-{row['model']}"
            activation = read(directory / "transition/activation.json")
            path = directory / "interstage-release.json"
            begin = activation["target_begin_ns"] - activation["release_wait_ns"]
            hbm, ref = {}, None
            if path.is_file():
                evidence = read(path)
                hbm, ref = evidence["observed"], file_ref(path)
                require(evidence["status"] == "pass" and set(hbm) == set(ROLES)
                        and all(len(value["memory_used_mib"]) == 8
                                and all(uuid.startswith("GPU-") and mib >= 0 for uuid, mib in value["memory_used_mib"].items())
                                and begin <= value["started_ns"] <= value["finished_ns"] <= row["target_begin_ns"]
                                for value in hbm.values()), "invalid pre-launch eight-GPU observation")
            transitions.append(dict(segment=step, old_model=row["old_model"], model=row["model"], release_begin_ns=begin,
                                    target_begin_ns=row["target_begin_ns"], hbm=hbm, evidence=ref,
                                    expected_sleeping=sorted(seen) if row["baseline"] == "B2" else []))
        seen.add(row["model"])
    return transitions


def audit_round(ref, baseline, stage, lock, handoff, matrix_pin, closure_pin, decode_root, disk_readbacks, pool_options,
                *, appendices=False):
    path = Path(ref["path"])
    root = path.parent
    prefix = "PD-V6-B1-V7C" if baseline == "B1" else "PD-V6-B2-V7B"
    capacity = pool_options.get("pool_gib", 813)
    tag = "-KV384" if capacity == 384 else ""
    require(path.is_absolute() and path.name == "result.json"
            and re.fullmatch(rf"{prefix}-{stage}{tag}-\d{{8}}T\d{{6}}Z", root.name), "wrong formal round path or run ID")
    result = read(path, ref["sha256"])
    direct = lock is None
    pin = None if direct else lock["sha256"]
    sequence = "S1" if stage == "CLOSURE" else stage
    verify = verify_formal_b1_result if baseline == "B1" else verify_formal_b2_result
    protocol = f"v7-{baseline.lower()}" + ("-production-closure" if stage == "CLOSURE" else "")
    require((result["protocol"], result["run_id"], result["baseline"], result["sequence"])
            == (protocol, root.name, baseline, sequence) and result["passed"] is True
            and result.get("host_kv_capacity_gib", 813) == capacity
            and result["formal_acceptance"] == verify(result), "round acceptance or Host KV capacity differs")
    if direct:
        require(stage in B2_SEQUENCES and result["qualification"] == f"direct-{stage.lower()}"
                and result.get("production_closure_sha256") is None
                and re.fullmatch(r"[0-9a-f]{64}", result["worker_inputs_sha256"]), "expected an explicit direct S1 round")
    else:
        require(result["v7_config_lock_sha256"] == pin, "round production lock differs")
    if not direct and baseline == "B1":
        require(result["v7_b2_handoff"] == handoff["identity"], "B1 was not bound to these B2 receipts")
    if not direct and stage != "CLOSURE":
        require(result["production_closure_sha256"] == closure_pin, "formal sequence does not pin its production closure")
    elif stage == "CLOSURE" and baseline == "B1":
        read_b1_production_closure(ref, Path(lock["lock"]), pin, Path(handoff["path"]), **pool_options)
    elif stage == "CLOSURE":
        read_b2_production_closure(ref, Path(lock["lock"]), pin, **pool_options)
    plans, plan_data = {}, {}
    for role in ROLES:
        file = root / f"plan-{role}.json"
        plan = read(file)
        require((plan["run_id"], plan["role"], plan["baseline"], plan["sequence"], plan["matrix_sha256"],
                 plan["host_kv_gib"], plan["weight_store_gib"])
                == (root.name, role, baseline, sequence, matrix_pin, capacity if role == "P" else 0,
                    864 if baseline == "B1" else 0) and (direct or plan["v7_config_lock_sha256"] == pin),
                "round plan differs from the recorded topology and pools")
        if direct:
            require(plan["qualification"] == result["qualification"]
                    and plan["worker_inputs_sha256"] == result["worker_inputs_sha256"],
                    "direct S1 plan and result use different worker inputs")
        plans[role], plan_data[role] = file_ref(file), plan
    require(plan_data["P"]["steps"] == plan_data["D"]["steps"], "P/D sequence plans differ")
    release = read(root / "release-both.json")
    require(release == result["release"] and set(release["nodes"]) == set(ROLES)
            and release["relative_clock_offset_seconds"] < .05 and release["common_zero_seconds"] >= 60 and
            all(release["nodes"][role]["shmem_bytes"] < GIB for role in ROLES), "round release did not qualify")
    trace = {r: file_ref(root / f"release-{r}.txt", r, source=release["nodes"][r]["trace"],
                          expected=release["nodes"][r]["trace_sha256"]) for r in ROLES}
    admission = read(root / "gpu-admission.json")
    if not direct:
        bound = admission[f"v7_{baseline.lower()}_config"]
        require(bound["lock_sha256"] == pin and Path(bound["lock_path"]) == Path(lock["lock"]),
                "two-host admission production lock differs")
    require(admission["run_id"] == root.name and admission["matrix_sha256"] == matrix_pin
            and admission["user_notified_before_gpu"] is True and set(admission["nodes"]) == set(ROLES)
            and all(row["initial_memory_mib"] == [0] * 8 and row["initial_compute_pids"] == [] and row["booking_id"]
                    for row in admission["nodes"].values()), "fresh two-host run admission cannot be verified")
    begin = result["memory"]["prefill"]["window_begin_wall_ns"]
    end = max(node["after"]["wall_ns"] for node in release["nodes"].values())
    require(all(node["booking_start_wall"] * SECOND <= begin < end <= node["booking_end_wall"] * SECOND
                for node in admission["nodes"].values()), "run or release falls outside the two-host reservation")
    rows, segment_refs, endpoints = audit_segments(root, result, plan_data, decode_root)
    setup_result = setup(root, baseline, result)
    standby = standby_transitions(root, rows) if appendices else ()
    mem = memory_ledger(root, result, decode_root, memory_phase_windows(setup_result, endpoints), standby)
    quality = {}
    for code, proof in result.get("models", {}).items():
        context, score = (lock_record(root, proof[k]) for k in ("context", "gsm8k"))
        quality[code] = dict(prompt_tokens=context["prompt_tokens"], rank_count=context["rank_count"],
                             rdma_bytes=context["transfer"]["rdma_bytes"], local_tokens=context["transfer"]["local_cache_tokens"],
                             computed_tokens=context["transfer"]["computed_tokens"], correct=score["correct"],
                             scoreable=score["scoreable"], minimum_correct=score["minimum_correct"], paired=score["paired"],
                             request_max_tokens=score.get("request_max_tokens", 4096),
                             accuracy_gate=result["gsm8k_reference"].get("accuracy_gate", True),
                             evidence={k: file_ref(root / value["path"], expected=value["sha256"]) for k, value in proof.items()})
    pools = [result["host_kv_pool_container_id"], *result.get("store_pool_container_ids", {}).values()]
    if baseline == "B1" or direct:
        require(sorted(ref["pools"]) == sorted(pools), "queue pool receipt differs")
    if baseline == "B1":
        require(B1_PLAN_RE.fullmatch(root.name), "not a formal B1 run ID")
    return dict(baseline=baseline, stage=stage, run_id=root.name, begin_wall_ns=begin, release_end_wall_ns=end,
                common_zero_seconds=release["common_zero_seconds"], memory=mem, quality=quality, pools=pools,
                **({"worker_inputs_sha256": result["worker_inputs_sha256"]} if direct else {}),
                disk_ledger=disk_ledger(root, result, plans, disk_readbacks.pop(root.name, None)),
                setup=setup_result,
                result=file_ref(path, expected=ref["sha256"]), plans=plans, release_traces=trace, segments=segment_refs,
                receipts={name: file_ref(root / name) for name in (
                    "gpu-admission.json", "memory-both.json", "release-both.json", "services-start.json", "services-setup-clock.json",
                    "lmcache/physical-pin.json")}), rows, plan_data


def audit_worker_settings(plan, locked_workers):
    role = plan["role"]
    require(set(plan["workers"]) == set(NAMES), "the actual plan has a different model set")
    for collection in ("workers", "store_workers"):
        for code, worker in plan.get(collection, {}).items():
            expected = locked_workers[(code, role)]
            actual = worker["engine"]
            require(all(worker[k] == expected[k] for k in ("image_id", "checkpoint", "checkpoint_revision", "mounts_rw"))
                    and all(actual.get(k) == expected["engine"].get(k) for k in COMMON_ENGINE_FIELDS)
                    and actual["kv_transfer_config"]["engine_id"] == f"{plan['run_id']}-{role}-{code}",
                    f"launched {plan['baseline']} {role}/{code} settings differ from the common lock")


def is_direct_s1(receipt):
    return receipt.get("protocol") == DIRECT_RECEIPT or receipt.get("qualification") == DIRECT_QUALIFICATION


def direct_round_refs(path, baseline, receipt):
    if receipt.get("protocol") == DIRECT_SERIES_RECEIPT:
        require(receipt["passed"] is True and receipt["baseline"] == baseline and receipt["host_kv_gib"] == 813
                and set(receipt["results"]) == set(B2_SEQUENCES), "invalid direct series receipt")
        refs = receipt["results"]
        matrix = read(Path(refs["S1"]["path"]).with_name("plan-P.json"))["matrix_sha256"]
        require(re.fullmatch(r"[0-9a-f]{64}", matrix), "invalid direct series matrix digest")
        return refs, matrix
    ref, matrix = direct_s1_ref(path, baseline, receipt)
    return {"S1": ref}, matrix


def nvme_round_refs(baseline, receipt):
    require(receipt["protocol"] == NVME_SERIES_RECEIPT and receipt["baseline"] == baseline
            and receipt["passed"] is True and receipt["host_kv_gib"] == 813
            and set(receipt["results"]) == set(B2_SEQUENCES), "need a complete NVMe series receipt")
    config = receipt["configuration"]
    lock_path = Path(config["runtime"]) / "nvme-config-lock.json"
    lock = read(lock_path, config["lock_sha256"])
    require(lock["protocol"] == "v7-nvme-config-lock" and lock["baseline"] == baseline,
            "NVMe report lock belongs to another baseline")
    matrices = dict.fromkeys(B2_SEQUENCES, lock["matrix_sha256"])
    if baseline == "B1":
        frozen_path = Path(receipt["frozen_s1"]["path"])
        frozen = read(frozen_path, receipt["frozen_s1"]["sha256"])
        refs, matrices["S1"] = direct_round_refs(frozen_path, baseline, frozen)
        require(refs == {"S1": receipt["results"]["S1"]}, "NVMe B1 series changed the frozen S1 reference")
    return receipt["results"], matrices


def direct_s1_ref(path, baseline, receipt):
    if receipt.get("protocol") == DIRECT_RECEIPT:
        require(receipt["passed"] is True and receipt["baseline"] == baseline and receipt["scope"] == "s1-first"
                and receipt["host_kv_gib"] == 813 and set(receipt["results"]) == {"S1"}, "invalid direct S1 receipt")
        ref = receipt["results"]["S1"]
        matrix = receipt["matrix_sha256"]
    else:
        ref = {k: v for k, v in file_ref(path).items() if k in ("path", "sha256")}
        ref["pools"] = [receipt["host_kv_pool_container_id"], *receipt.get("store_pool_container_ids", {}).values()]
        matrix = read(path.parent / "plan-P.json")["matrix_sha256"]
    require(re.fullmatch(r"[0-9a-f]{64}", matrix), "invalid direct S1 matrix digest")
    return ref, matrix


def mixed_b2_ref(path):
    receipt = read(path)
    require(receipt["passed"] is True and receipt["baseline"] == "B2" and receipt["host_kv_gib"] == 813
            and len(receipt["results"]) == 1, "invalid accepted mixed B2 receipt")
    (sequence, ref), = receipt["results"].items()
    require(sequence in ("S1", "S2"), "mixed B2 S3 is a failed historical round")
    return sequence, ref


def decode_files_from(b1_path, b2_path, *, startup=False, mixed_b2=()):
    """Emit an exact Decode-copy allowlist from completed pinned Prefill receipts."""
    paths = {name: path for name, path in (("B1", b1_path), ("B2", b2_path)) if path is not None}
    selected = {name: read(path) for name, path in paths.items()}
    require(bool(selected), "Decode manifest requires at least one accepted batch")
    if any(receipt.get("protocol") == NVME_SERIES_RECEIPT for receipt in selected.values()):
        refs = {name: nvme_round_refs(name, receipt)[0] for name, receipt in selected.items()}
        files = decode_files(refs, tuple(B2_SEQUENCES), 813, None, None, startup=startup)
        if mixed_b2:
            mixed = dict(mixed_b2_ref(path) for path in mixed_b2)
            require(len(mixed_b2) == 2 and set(mixed) == {"S1", "S2"}, "need mixed B2 S1 and S2")
            files += decode_files({"B2": mixed}, ("S1", "S2"), 813, None, None, startup=startup)
        require(len(files) == len(set(files)), "NVMe and mixed Decode input paths overlap")
        return sorted(files)
    require(not mixed_b2, "mixed B2 readback requires an NVMe series receipt")
    if any(is_direct_s1(receipt) or receipt.get("protocol") == DIRECT_SERIES_RECEIPT for receipt in selected.values()):
        require(all(is_direct_s1(receipt) or receipt.get("protocol") == DIRECT_SERIES_RECEIPT for receipt in selected.values()),
                "cannot mix direct and closure-qualified receipts")
        refs = {name: direct_round_refs(paths[name], name, receipt)[0] for name, receipt in selected.items()}
        stages = tuple(next(iter(refs.values())))
        require(all(set(rows) == set(stages) for rows in refs.values()), "direct baseline scopes differ")
        return decode_files(refs, stages, 813, None, None, startup=startup)
    refs, identity, lock = {}, None, next(iter(selected.values()))["configuration_lock"]
    pin = lock["sha256"]
    locked = read(Path(lock["lock"]), pin)
    require(locked["protocol"] == "v7-b2-config-lock" and locked["agents_sha256"] == B2_AGENTS_SHA256
            and locked == read(Path(lock["archive"]), pin), "Decode manifest lock or AGENTS differs")
    for baseline, receipt in selected.items():
        require(receipt["passed"] is True and receipt["configuration_lock"] == lock,
                "Decode manifest requires accepted batches sharing one lock")
        if baseline == "B1":
            handoff = receipt["b2_handoff"]
            handoff_path = Path(handoff["path"])
            declared = handoff["identity"]
            require(handoff["sha256"] == declared["manifest_sha256"], "B1 handoff SHA differs")
        else:
            handoff_path = Path(receipt["b1_handoff"])
            declared = {key: receipt[key] for key in ("manifest_sha256", "closure_sha256", "runs")}
            declared.update({key: receipt[key] for key in ("host_kv_gib", "scope") if key in receipt})
        capacity = declared.get("host_kv_gib", 813)
        require(capacity in (813, 384), "unsupported Decode manifest pool capacity")
        observed, index = b2_handoff_identity(handoff_path, pin, **({"pool_gib": 384} if capacity == 384 else {}))
        require(observed == declared and (identity is None or identity == observed),
                "Decode manifest handoff differs from the accepted batch")
        identity = observed
        refs[baseline] = receipt["results"] if baseline == "B1" else {"CLOSURE": index["closure"], **index["sequences"]}
        stages = ("CLOSURE", *formal_sequences(identity.get("scope"), capacity))
        require(set(refs[baseline]) == set(stages), "Decode manifest needs the completed closure and scheduled sequences")

    capacity = identity.get("host_kv_gib", 813)
    return decode_files(refs, stages, capacity, identity, pin, startup=startup)


def decode_files(refs, stages, capacity, identity, pin, *, startup):
    files, seen_runs = [], set()
    direct = identity is None
    suffix = "-KV384" if capacity == 384 else ""
    for baseline, rounds in refs.items():
        prefix, verify = (("PD-V6-B1-V7C", verify_formal_b1_result) if baseline == "B1" else
                          ("PD-V6-B2-V7B", verify_formal_b2_result))
        for stage in stages:
            entry = rounds[stage]
            path = Path(entry["path"])
            run = path.parent.name
            require(re.fullmatch(rf"{prefix}-{stage}{suffix}-\d{{8}}T\d{{6}}Z", run) and run not in seen_runs
                    and path == PREFILL_RUNS / run / "result.json" and path.resolve(strict=True) == path,
                    "Decode manifest result path is not a unique native Prefill round")
            result = read(path, entry["sha256"])
            protocol = f"v7-{baseline.lower()}" + ("-production-closure" if stage == "CLOSURE" else "")
            sequence = "S1" if stage == "CLOSURE" else stage
            require((result["run_id"], result["protocol"], result["baseline"], result["sequence"])
                    == (run, protocol, baseline, sequence) and result["passed"] is True
                    and result.get("host_kv_capacity_gib", 813) == capacity
                    and result["formal_acceptance"] == verify(result),
                    "Decode manifest result does not match its accepted batch")
            if direct:
                require(result["qualification"] == f"direct-{stage.lower()}", "Decode manifest requires a matching direct run")
            else:
                require(result["v7_config_lock_sha256"] == pin
                        and (stage == "CLOSURE" or result["production_closure_sha256"] == rounds["CLOSURE"]["sha256"])
                        and (baseline == "B2" or result["v7_b2_handoff"] == identity),
                        "Decode manifest result does not match the lock, closure or handoff")
            seen_runs.add(run)
            anchor = DECODE_RUNS / run
            memory_file = anchor / "memory-D-1s.jsonl"
            memory = result["memory"]["decode"]
            require((memory["run_id"], memory["role"], memory["trace"]) == (run, "D", memory_file.as_posix())
                    and all(memory[key] is True for key in ("passed", "attribution_complete", "window_complete")),
                    "Decode memory trace is not the accepted native run file")
            files.append(memory_file.relative_to(DECODE_RUNS).as_posix())
            for segment in result["segments"]:
                code, index, action = (segment[key] for key in ("model", "step", "action"))
                store = (segment.get("store") or {}).get("D")
                if not store and (not startup or action == "wake_checkpoint_same_worker"):
                    continue
                worker = anchor / code / "output" / f"{index:02d}"
                start = read(path.parent / f"{index:02d}-{code}" / "transition/target-start.json")["D"]
                ack = start["receipt"]
                require(start["ok"] is True and (ack["role"], ack["stage"], ack["engine_id"], ack["cold_timing_directory"])
                        == ("D", "started", f"{run}-D-{code}", (worker / "cold-timings").as_posix()),
                        "Decode Worker startup does not bind the native segment directory")
                if store:
                    log = worker / "store-start.log"
                    require(store["raw_path"] == log.as_posix() and ack["store"] == store,
                            "Decode Store log is not the accepted native run file")
                    files.append(log.relative_to(DECODE_RUNS).as_posix())
                if startup:
                    files.extend((worker / name).relative_to(DECODE_RUNS).as_posix() for name in
                                 ("launch.json", "worker.json", "jit-cache-before-start.json", "jit-cache-at-ready.json"))
    return sorted(files)


def audit_failed_attempts(paths, accepted_runs):
    failed = []
    for path in paths:
        row = read(path)
        require(row.get("passed") is False and row.get("run_id") not in accepted_runs and row.get("run_id"),
                "failure index must reference a distinct failed run receipt")
        failed.append(dict(run_id=row["run_id"], errors=row.get("errors", row.get("error")), receipt=file_ref(path)))
    return failed


def audit_direct_s1(paths, receipts, decode_root, failures, disk_readbacks):
    runs, rows, matrix_pins = [], [], {}
    full = receipts["B1"].get("protocol") == DIRECT_SERIES_RECEIPT
    sequences = tuple(B2_SEQUENCES) if full else ("S1",)
    for baseline in ("B2", "B1"):
        refs, matrix_pins[baseline] = direct_round_refs(paths[baseline], baseline, receipts[baseline])
        require(set(refs) == set(sequences), "direct baseline scopes differ")
        settings, worker_pin = None, None
        for seq in sequences:
            info, segments, plans = audit_round(refs[seq], baseline, seq, None, None, matrix_pins[baseline], None,
                                                decode_root, disk_readbacks, {})
            info["worker_settings"] = {}
            for role, plan in plans.items():
                collections = ("workers", "store_workers") if baseline == "B1" else ("workers",)
                for collection in collections:
                    require(set(plan[collection]) == set(NAMES), "direct plan has a different model set")
                    info["worker_settings"].setdefault(role, {})[collection] = {
                        code: dict(image_id=worker["image_id"], engine={k: worker["engine"].get(k) for k in COMMON_ENGINE_FIELDS})
                        for code, worker in plan[collection].items()}
            if settings is None:
                settings, worker_pin = info["worker_settings"], info["worker_inputs_sha256"]
            require(info["worker_settings"] == settings and info["worker_inputs_sha256"] == worker_pin,
                    f"{baseline} {seq} changed accepted worker inputs")
            runs.append(info)
            rows.extend(segments)
    ordered = sorted(runs, key=lambda row: row["begin_wall_ns"])
    pools = [pool for row in runs for pool in row["pools"]]
    require(len({r["run_id"] for r in runs}) == len(runs) and len(set(pools)) == len(pools)
            and all(a["release_end_wall_ns"] <= b["begin_wall_ns"] for a, b in zip(ordered, ordered[1:])),
            "overlapping direct runs, reused pool or repeated run ID")
    require(Counter((r["baseline"], r["sequence"], r["segment"], r["model"]) for r in rows)
            == {(b, seq, i, model): 1 for b in paths for seq in sequences for i, model in enumerate(B2_SEQUENCES[seq])},
            "direct report needs seven accepted positions per baseline and sequence")
    require(not disk_readbacks, "a B2 disk readback does not belong to this batch")
    handoff = receipts["B1"].get("b2_handoff")
    handoff_ref = None
    if handoff is not None:
        source = Path(handoff["path"])
        handoff_ref = file_ref(source, expected=handoff["sha256"])
        pins = read(source, handoff["sha256"])["results"]
        require(all(pins[r["stage"]]["sha256"] == r["result"]["sha256"] for r in runs if r["baseline"] == "B2"),
                "B1 queue selected different B2 results")
    kimi = receipts["B1"].get("kimi_store")
    kimi_ref = None if kimi is None else dict(host=ROLES["D"], path=kimi["receipt"], bytes=None, sha256=kimi["sha256"])
    scope = "direct-series" if full else "s1-first"
    return dict(schema="1p1d-v7-first-batch", passed=True, scope=scope, qualification=DIRECT_QUALIFICATION,
                matrix_sha256_by_baseline=matrix_pins, configuration_lock=None, host_kv_capacity_gib=813,
                observations_per_position=1, formal_segments_per_baseline=7 * len(sequences),
                formal_receipts={b: file_ref(path) for b, path in paths.items()}, runs=runs,
                b2_handoff=handoff_ref, kimi_decode_store_copy=kimi_ref,
                listed_failed_attempts=audit_failed_attempts(failures, {r["run_id"] for r in runs}),
                qualified_for_primary_figures=False), rows


def nvme_comparisons(rows, mixed_rows):
    def key(row):
        return row["sequence"], row["segment"], row["old_model"], row["model"]

    source = {name: {key(row): row for row in records}
              for name, records in (("B1", [row for row in rows if row["baseline"] == "B1"]),
                                    ("B2", [row for row in rows if row["baseline"] == "B2"]),
                                    ("mixed", mixed_rows))}
    require(len(source["B1"]) == len(source["B2"]) == 21 and source["B1"].keys() == source["B2"].keys(),
            "NVMe comparison requires seven matching positions in each of three sequences")
    require(len(source["mixed"]) == 14 and source["mixed"].keys() ==
            {position for position in source["B2"] if position[0] in ("S1", "S2")},
            "mixed B2 comparison requires accepted S1/S2 and no S3 sample")
    compared = []
    for reference, target in (("mixed", "B2"), ("B2", "B1")):
        for (sequence, segment, old, code), current in source[target].items():
            previous = source[reference].get((sequence, segment, old, code))
            compared.append(dict(reference=reference, target=target, sequence=sequence, segment=segment,
                                 old_model=old, model=code, n=int(previous is not None),
                                 reference_run=previous["run_id"] if previous else None, target_run=current["run_id"],
                                 reference_total_s=previous["total_s"] if previous else None,
                                 target_total_s=current["total_s"],
                                 delta_total_s=current["total_s"] - previous["total_s"] if previous else None,
                                 reference_net_s=previous["net_s"] if previous else None, target_net_s=current["net_s"],
                                 delta_net_s=current["net_s"] - previous["net_s"] if previous else None))
    return compared


def nvme_worker_settings(plans):
    return {role: {collection: {
        code: dict(image_id=worker["image_id"], checkpoint=worker["checkpoint"],
                   store=(worker.get("store_artifact") or {}).get("path"),
                   transport=worker["engine"]["kv_transfer_config"]["kv_connector"],
                   engine={k: worker["engine"].get(k) for k in COMMON_ENGINE_FIELDS})
        for code, worker in plan[collection].items()}
        for collection in ("workers", "store_workers") if collection in plan}
        for role, plan in plans.items()}


def audit_nvme_series(paths, receipts, decode_root, failures, disk_readbacks, mixed_b2):
    require(len(mixed_b2) == 2, "provide the two accepted mixed B2 receipts")
    runs, rows, mixed_runs, mixed_rows = [], [], [], []
    matrices = {}
    for baseline, receipt in receipts.items():
        refs, matrices[baseline] = nvme_round_refs(baseline, receipt)
        for seq in B2_SEQUENCES:
            ref = refs[seq]
            if baseline == "B2":
                disk_ref = ref["disk_readback"]
                disk_path = Path(disk_ref["path"])
                disk = read(disk_path, disk_ref["sha256"])
                require(disk["run_id"] not in disk_readbacks, "B2 has two disk readbacks for the same run")
                disk_readbacks[disk["run_id"]] = disk_path, disk
            run, entries, plans = audit_round(ref, baseline, seq, None, None, matrices[baseline][seq], None,
                                               decode_root, disk_readbacks, {}, appendices=True)
            root = Path(ref["path"]).parent
            for entry in entries:
                if entry["action"] == "load_safetensors_cold":
                    cold = read(root / f"{entry['segment']:02d}-{entry['model']}" / "cold-admission.json")
                    require(all(cold[role]["mount_fs"] == "xfs" and cold[role]["mount_source"].startswith("/dev/nvme")
                                and 0 <= cold[role]["resident_ratio"] < .01 for role in ROLES),
                            "NVMe primary report requires local cold-page qualification")
            if (baseline, seq) != ("B1", "S1"):
                admission = read(root / "gpu-admission.json")["v7_nvme"]
                handoff = read(Path(admission["path"]), ref["handoff_sha256"])
                require((handoff["run_id"], handoff["baseline"], handoff["sequence"]) == (root.name, baseline, seq)
                        and admission["sha256"] == ref["handoff_sha256"]
                        and admission["lock_sha256"] == receipt["configuration"]["lock_sha256"],
                        "NVMe receipt does not bind the actual run handoff")
                run["nvme_handoff"] = file_ref(Path(admission["path"]), expected=admission["sha256"])
            run["worker_settings"] = nvme_worker_settings(plans)
            runs.append(run)
            rows.extend(entries)
    for path in mixed_b2:
        seq, ref = mixed_b2_ref(path)
        matrix = read(Path(ref["path"]).with_name("plan-P.json"))["matrix_sha256"]
        run, entries, plans = audit_round(ref, "B2", seq, None, None, matrix, None,
                                          decode_root, disk_readbacks, {}, appendices=True)
        run["worker_settings"] = nvme_worker_settings(plans)
        run["medium"] = "mixed"
        mixed_runs.append(run)
        mixed_rows.extend(row | {"medium": "mixed"} for row in entries)
    ordered = sorted(runs, key=lambda run: run["begin_wall_ns"])
    pools = [pool for run in runs for pool in run["pools"]]
    active_runs = {run["run_id"] for run in (*runs, *mixed_runs)}
    require(len(active_runs) == 8 and len(set(pools)) == len(pools)
            and all(a["release_end_wall_ns"] <= b["begin_wall_ns"] for a, b in zip(ordered, ordered[1:]))
            and not disk_readbacks, "NVMe run order, pool isolation or disk evidence differs")
    return dict(schema="1p1d-v7-nvme-series", passed=True, scope="nvme-series", qualification=DIRECT_QUALIFICATION,
                host_kv_capacity_gib=813, observations_per_position=1, formal_segments_per_baseline=21,
                matrix_sha256_by_run=matrices, configuration_lock=None, qualified_for_primary_figures=False,
                formal_receipts={name: file_ref(path) for name, path in paths.items()}, runs=runs,
                mixed_b2_receipts=[file_ref(path) for path in mixed_b2], mixed_b2_runs=mixed_runs,
                mixed_b2_recovery=list(recovery_breakdown(mixed_rows)),
                comparisons=nvme_comparisons(rows, mixed_rows),
                listed_failed_attempts=audit_failed_attempts(failures, active_runs)), rows


def audit_campaign(b1_path, b2_path, decode_root=None, failures=(), concurrency_audits=(), b2_disk_readbacks=(),
                   mixed_b2=()):
    paths = {"B1": b1_path, "B2": b2_path}
    receipts = {b: read(path) for b, path in paths.items()}
    b1, b2 = receipts.values()
    disk_readbacks = {}
    for path in b2_disk_readbacks:
        entry = read(path)
        require(entry["run_id"] not in disk_readbacks, "duplicate B2 disk readback")
        disk_readbacks[entry["run_id"]] = path, entry
    if b1.get("protocol") == NVME_SERIES_RECEIPT or b2.get("protocol") == NVME_SERIES_RECEIPT:
        require(not concurrency_audits, "use direct NVMe run evidence for comparison")
        return audit_nvme_series(paths, receipts, decode_root, failures, disk_readbacks, mixed_b2)
    require(not mixed_b2, "mixed B2 comparison requires NVMe series receipts")
    if b1.get("protocol") == DIRECT_SERIES_RECEIPT and b2.get("protocol") == DIRECT_SERIES_RECEIPT:
        require(not concurrency_audits, "direct series has no locked phase A concurrency probe")
        return audit_direct_s1(paths, receipts, decode_root, failures, disk_readbacks)
    if is_direct_s1(b1) or is_direct_s1(b2):
        require(is_direct_s1(b1) and is_direct_s1(b2), "cannot mix direct and closure-qualified receipts")
        require(not concurrency_audits, "direct S1 readback has no locked phase A concurrency probe")
        return audit_direct_s1(paths, receipts, decode_root, failures, disk_readbacks)
    require(b1["passed"] is True and b2["passed"] is True and b1["configuration_lock"] == b2["configuration_lock"],
            "need both completed first-batch receipts on the exact same lock")
    lock = b1["configuration_lock"]
    shared = Path(lock["lock"])
    locked = read(shared, lock["sha256"])
    require(locked["protocol"] == "v7-b2-config-lock" and locked["agents_sha256"] == B2_AGENTS_SHA256
            and locked == read(Path(lock["archive"]), lock["sha256"]) and set(locked["models"]) == set(NAMES),
            "the active AGENTS digest or production lock archive differs")
    matrix = locked["matrix_sha256"]
    handoff = b1["b2_handoff"]
    source = Path(b2["b1_handoff"])
    capacity = b2.get("host_kv_gib", 813)
    require(capacity in (813, 384) and handoff["identity"].get("host_kv_gib", 813) == capacity,
            "B1 and B2 receipts must use the same supported Host KV capacity")
    pool_options = {"pool_gib": capacity} if capacity == 384 else {}
    identity = verify_b2_for_b1(source, shared, lock["sha256"], matrix, **pool_options)
    mirror_id, index = b2_handoff_identity(Path(handoff["path"]), lock["sha256"], **pool_options)
    require(identity == handoff["identity"] == mirror_id and identity["manifest_sha256"] == handoff["sha256"]
            and all(b2[key] == value for key, value in identity.items()), "B1 consumed a different B2 handoff")
    scope = identity.get("scope")
    sequences = formal_sequences(scope, capacity)
    stages = ("CLOSURE", *sequences)
    raw_audits = {}
    for path in concurrency_audits:
        data = read(path)
        code = data["model"]
        require(code in NAMES and code not in raw_audits and data["passed"] is True,
                "invalid or duplicate raw concurrency audit")
        raw_audits[code] = path, data
    config, candidate = {}, {}
    for code, row in locked["models"].items():
        feature = row["features"]["concurrency"]
        concurrency = lock_record(shared.parent, feature["evidence"])
        if not isinstance(concurrency, dict) or concurrency.get("passed") is not True:
            raise ValueError(f"missing actual concurrency receipt for {code}")
        jit = lock_record(shared.parent, row["features"]["jit"]["evidence"])
        cfg = config[code] = dict(roles={}, features=row["features"], concurrency=concurrency)
        if context_fallback := row["features"]["context"].get("production_fallback_evidence"):
            cfg["context_fallback"] = lock_record(shared.parent, context_fallback)
        if budget_fallback := row.get("gpu_budget_fallback_evidence"):
            cfg["gpu_budget_fallback"] = lock_record(shared.parent, budget_fallback)
        if prefill_headroom := row.get("prefill_headroom_evidence"):
            cfg["prefill_headroom"] = lock_record(shared.parent, prefill_headroom)
        if prefill_request := row.get("prefill_request_fallback_evidence"):
            cfg["prefill_request_fallback"] = lock_record(shared.parent, prefill_request)
        if row["features"]["batch"].get("failure", {}).get("kind") == "v4_native_capacity":
            cfg["prefill_batch_fallback"] = lock_record(shared.parent, row["features"]["batch"]["failure"])
        if batch_headroom := row.get("prefill_batch_headroom_evidence"):
            cfg["prefill_batch_headroom"] = lock_record(shared.parent, batch_headroom)
        if decode_warmup := row.get("decode_warmup_fallback_evidence"):
            cfg["decode_warmup_fallback"] = lock_record(shared.parent, decode_warmup)
        if code in raw_audits:
            path, data = raw_audits[code]
            result = lock_record(shared.parent, feature["result"])
            pins = data["source_sha256"]
            require(data["run_id"] == result["run_id"] and pins["result.json"] == feature["result"]["sha256"]
                    and pins[f"00-{code}/concurrency/concurrency.json"] == feature["evidence"]["sha256"]
                    and all(pins[f"plan-{role}.json"] == feature["plans"][role]["sha256"] for role in ROLES)
                    and data["configured_role_caps"] == concurrency["configured_caps"]
                    and data["request_count"] == concurrency["verified_response_shapes"]
                    and data["observed_at_cap"] == concurrency["observed_at_cap"]
                    and {role: sample["peak"]["running"] for role, sample in data["scheduler"].items()}
                    == concurrency["peak_running"], "raw concurrency audit differs from the locked probe")
            cfg["concurrency_raw_audit"] = dict(receipt=file_ref(path), client_peak_inflight=data["client_peak_inflight"],
                                                scheduler=data["scheduler"], source_files=len(pins))
        for role in ROLES:
            ref = row["plans"][role]
            record = lock_record(shared.parent, ref)
            worker = candidate[(code, role)] = record["workers"][code]
            runtime = row["runtime"][role]
            runtime_refs = {key: file_ref(shared.parent / item["path"], expected=item["sha256"])
                            for key, item in runtime.items() if isinstance(item, dict) and {"path", "sha256"} <= item.keys()}
            cfg["roles"][role] = dict(engine={k: worker["engine"].get(k) for k in COMMON_ENGINE_FIELDS},
                                     versions={key: runtime[key] for key in ("vllm", "lmcache", "nixl", "ucx")},
                                     image_id=worker["image_id"], kv_layout=runtime["kv_layout"], runtime_evidence=runtime_refs,
                                     jit=dict(verified_compiled_reads=len(jit["roles"][role]["verified_existing_access"]),
                                              native_hit_rate=jit["roles"][role]["native_hit_rate"], run_ids=jit["run_ids"],
                                              qualification_cache_path=jit["roles"][role]["cache_path"],
                                              formal_cache_path=worker["mounts_rw"][0]["source"]),
                                     plan=file_ref(shared.parent / ref["path"], expected=ref["sha256"]))
        if code == "D":
            audit = row["gpu_budget_audit"]
            data = lock_record(shared.parent, audit)
            cfg["gpu_budget_audit"] = dict(reference=file_ref(shared.parent / audit["path"], expected=audit["sha256"]),
                                           observed_ratio=data["ratio"], roles={role: {
                                               name: data["roles"][role][name] for name in (
                                                   "reported_total_mib", "ratio_bound_gib", "logged_weight_gib", "gap_gib")}
                                                                                  for role in ROLES})
    b2_refs = {"CLOSURE": index["closure"], **index["sequences"]}
    cases = {"B2": b2_refs, "B1": b1["results"]}
    require(all(set(refs) == set(stages) for refs in cases.values()), "missing closure or scheduled sequences")
    runs, rows, seen_pools, seen_ids, previous = [], [], set(), set(), 0
    for baseline, refs in cases.items():
        for stage in stages:
            info, segments, plans = audit_round(refs[stage], baseline, stage, lock, handoff, matrix,
                                                 refs["CLOSURE"]["sha256"], decode_root, disk_readbacks, pool_options)
            require(info["begin_wall_ns"] >= previous and info["run_id"] not in seen_ids
                    and not seen_pools.intersection(info["pools"]), "overlapping run, reused pool, or repeated run ID")
            for plan in plans.values():
                audit_worker_settings(plan, candidate)
            seen_ids.add(info["run_id"])
            seen_pools.update(info["pools"])
            previous = info["release_end_wall_ns"]
            runs.append(info)
            if stage != "CLOSURE":
                rows.extend(segments)
    require(not disk_readbacks, "a B2 disk readback does not belong to this batch")
    count = 7 * len(sequences)
    require(Counter(row["baseline"] for row in rows) == {"B2": count, "B1": count}
            and Counter((row["baseline"], row["sequence"], row["segment"]) for row in rows)
            == {(baseline, seq, n): 1 for baseline in cases for seq in sequences for n in range(7)},
            "need exactly one accepted observation in each scheduled formal position")
    failed = audit_failed_attempts(failures, seen_ids)
    kimi = b1["kimi_store"]
    kimi_ref = dict(host=ROLES["D"], path=kimi["receipt"], bytes=None, sha256=kimi["sha256"])
    return dict(schema="1p1d-v7-first-batch", passed=True, agents_sha256=B2_AGENTS_SHA256, matrix_sha256=matrix,
                host_kv_capacity_gib=capacity, observations_per_position=1, formal_segments_per_baseline=count,
                **({"scope": scope} if scope else {}),
                configuration_lock=file_ref(Path(lock["archive"]), expected=lock["sha256"]),
                b2_handoff=file_ref(source, expected=handoff["sha256"]), kimi_decode_store_copy=kimi_ref,
                formal_receipts={"B1": file_ref(b1_path), "B2": file_ref(b2_path)}, config=config, runs=runs,
                listed_failed_attempts=failed, qualified_for_primary_figures=False,
                equal_memory_limit_gib_per_node=1750, equal_kv_limit_gib=384, probes_384_in_batch=0,
                locked_pool_384_runs=len(runs) if capacity == 384 else 0), rows


def md_table(headers, rows):
    escape = lambda value: str(value).replace("|", "\\|").replace("\n", " ")
    return ["", "| " + " | ".join(headers) + " |", "| " + " | ".join("---" for _ in headers) + " |",
            *("| " + " | ".join(escape(cell) for cell in row) + " |" for row in rows), ""]


def fmt(value, divisor=1):
    return "null" if value is None else f"{value / divisor:.3f}"


def per_role(row, field):
    return "/".join(fmt(row[f"{role}_{field}"]) for role in ROLES)


def clock_text(ns):
    return datetime.fromtimestamp(ns / SECOND, timezone.utc).isoformat(timespec="milliseconds")


def locked_configuration_text(plan, rounds):
    lines = ["", CONFIG_SECTION]
    settings, concurrency_rows = [], []
    for code, model in plan.items():
        concurrency = model["concurrency"]
        for role, cfg in model["roles"].items():
            engine, versions = cfg["engine"], cfg["versions"]
            settings.append((NAMES[code], role, "/".join(str(versions[k]) for k in ("vllm", "lmcache", "nixl", "ucx")),
                             f"{engine['tensor_parallel_size']}/{engine['data_parallel_size'] or 1}/"
                             f"{int(bool(engine['enable_expert_parallel']))}/{engine['pipeline_parallel_size']}",
                             f"{engine['max_model_len']:,}",
                             engine["max_num_batched_tokens"], engine["gpu_memory_utilization"],
                             f"{cfg['kv_layout']['cache_dtype']}/{cfg['kv_layout']['block_size_override'] or '引擎默认'}",
                             f"{engine['enable_prefix_caching']}/{cuda_graph_enabled(engine)}"))
            concurrency_rows.append((NAMES[code], role, concurrency["configured_caps"][role], engine["max_num_seqs"],
                                     concurrency["peak_running"][role], "是" if concurrency["observed_at_cap"][role] else "否",
                                     f"{concurrency['verified_response_shapes']}/{concurrency['requested']}"))
    lines += md_table(("模型", "角色", "vLLM/LMCache/NIXL/UCX", "TP/DP/EP/PP", "上下文上限",
                       "批 token", "GPU 预算比例", "KV dtype/页 token 配置", "Prefix/Graph"), settings)
    lines += ["Prefix/Graph 列来自锁定的 Worker 配置。证据索引列出已回读的启动参数和原始 Worker 配置。"
              "正式轮的捕图端点在表 E4 单列。逐请求 Graph 回放来自阶段 A，正式轮未单独采集。"]
    lines += md_table(("模型", "角色", "角色配置上限", "单 DP rank 上限", "实测活跃峰", "实测触顶", "整次负载响应通过/请求"),
                      concurrency_rows)
    lines += ["并发峰来自阶段 A 的服务端计数，表示该次负载实测的活跃峰值。未触顶时仍缺引擎达到配置上限或实际容量上限的证据。"
              "KV dtype 或页大小若由引擎决定，表中保留配置原值。EAGLE3、Decode 并行和上下文的回退证据按模型列在同一配置锁中。", ""]
    lines += md_table(("基线", "轮次", "协议 KV-L3"), (
        (run["baseline"], run["stage"], "未接入" if run["setup"].get("kv_l3", {}).get("status") == "not_connected" else "null")
        for run in rounds))
    lines += ["KV-L3 依据同轮 Prefill 的 LMCache 启动状态。持久存储适配器数为零且列表为空时记为未接入，原状态索引随轮次保留。"]
    replay = [(NAMES[code], role, audit["client_peak_inflight"], row["peak"]["waiting"], row["peak"]["total"],
               row["in_request_window"], audit["source_files"])
              for code, config in plan.items() if (audit := config.get("concurrency_raw_audit"))
              for role, row in audit["scheduler"].items()]
    if replay:
        lines += md_table(("模型", "角色", "客户端在途峰", "引擎排队峰", "引擎在途峰", "窗内采样", "复算原始文件数"), replay)
        lines += ["引擎在途峰取同一次采样的活跃与排队之和的最大值。客户端在途峰来自请求发出至收到完整响应的重叠区间。", ""]
    gpu = plan["D"]["gpu_budget_audit"]
    lines += md_table(("V4 角色", "H20 MiB/rank", "原预算 GiB/rank", "权重 GiB/rank", "原预算余量 GiB/rank", "实用比例"), (
        (role, item["reported_total_mib"], fmt(item["ratio_bound_gib"]), fmt(item["logged_weight_gib"]),
         fmt(item["gap_gib"]), plan["D"]["roles"][role]["engine"]["gpu_memory_utilization"])
        for role, item in gpu["roles"].items()))
    if glm := plan["G"].get("context_fallback"):
        lines += [f"GLM-5.3 原上下文 {glm['prior_context']:,} 在三模型闭环中超出两端原生 KV 预算。"
                  f"配置锁选用 {glm['selected_context']:,}，单模型复验 `{glm['qualified_single_model_run']}`。"]
    if v4 := plan["D"].get("gpu_budget_fallback"):
        lines += [f"V4 在三模型闭环中以 `{v4['prior_ratio']:.2f}` 启动预热时显存不足。"
                  f"阶段 A 选用 `{v4['selected_ratio']:.2f}`，每 rank 名义多留 {v4['nominal_headroom_gib']:.2f} GiB，"
                  f"单模型复验 `{v4['qualified_single_model_run']}`。"]
        if rejection := v4.get("context_capacity_rejection"):
            lines += [f"V4 D 端在 `{v4['selected_ratio']:.2f}` 下原生 KV 可用 {rejection['observed_kv_gib']:.2f} GiB，"
                      f"原上下文 {rejection['requested_context']:,} 需要 {rejection['required_kv_gib']:.2f} GiB。"
                      f"当时选用 {v4['selected_context']:,}，长文验收为实际跨机输入 32,768 token。"]
    if split := plan["D"].get("prefill_headroom"):
        prefill = split["prefill"]
        lines += [f"V4 在 `{split['run_id']}` 的 P 端预热需要 {prefill['allocation_mib']:.0f} MiB，"
                  f"当时可用 {prefill['free_mib']:.0f} MiB。随后选用 P `{split['selected_prefill_ratio']:.2f}`、"
                  f"D `{split['selected_decode_ratio']:.2f}`。同配置长文、并发与同一 Worker 唤醒见 `{split['accepted_context_probe']}`。"]
    if request_fallback := plan["D"].get("prefill_request_fallback"):
        prefill = request_fallback["prefill"]
        selected = request_fallback["proposed"]
        lines += [f"V4 在 `{request_fallback['run_id']}` 已通过预热，P `{prefill['ratio']:.2f}` 的首条 "
                  f"{prefill['batch_tokens']:,} token 请求在压缩注意力 kernel 报显存不足。"
                  f"后续复验使用 P `{request_fallback['selected_prefill_ratio']:.2f}`、D `{request_fallback['selected_decode_ratio']:.2f}`，"
                  f"双端上下文 {selected['context']:,}。32K、并发和唤醒同轮证据见 `{request_fallback['accepted_context_probe']}`。"]
    if batch_fallback := plan["D"].get("prefill_batch_fallback"):
        lines += [f"V4 在 `{batch_fallback['run_id']}` 以 {batch_fallback['prior_batch_tokens']:,} 分块时，"
                  f"P 端 KV 准入需要 {batch_fallback['required_kv_gib']:.2f} GiB，当时可用 {batch_fallback['available_kv_gib']:.2f} GiB。"
                  f"P 分块降到 {batch_fallback['selected_batch_tokens']:,}，原生公式重算需求为 "
                  f"{batch_fallback['estimates']['selected_gib']:.2f} GiB，实机 32K 验收见 `{batch_fallback['approved_probe']}`。"]
    if headroom := plan["D"].get("prefill_batch_headroom"):
        lines += [f"8K 分块的早期 P `{headroom['prior_prefill_ratio']:.2f}` 复验动态分配了 "
                  f"{headroom['prior_prefill_kv_gib']:.2f} GiB KV。随后 P `{headroom['selected_prefill_ratio']:.2f}` "
                  f"复验实测为 {headroom['selected_prefill_kv_gib']:.2f} GiB，该次 D 为 `{headroom['selected_decode_ratio']:.2f}`。"]
    if decode := plan["D"].get("decode_warmup_fallback"):
        lines += [f"V4 Decode 在 `{decode['failed_run_id']}` 通过原生 KV 容量检查后，"
                  f"以 `{decode['prior_decode_ratio']:.2f}`、{decode['prior_batch_tokens']:,} 分块进行 DeepGEMM 预热时显存不足。"
                  f"后续选用 D `{decode['selected_decode_ratio']:.2f}`、{decode['selected_batch_tokens']:,} 分块，"
                  f"保留 Graph 32。实测 D KV 为 {decode['selected_decode_kv_gib']:.2f} GiB，"
                  f"32K 实传及原 Worker 回访见 `{decode['selected_run_id']}`。"]
    fallbacks = [(NAMES[code], name, feature.get("reason", "根据配置锁的原始回执降级"))
                 for code, model in plan.items() for name, feature in model["features"].items() if feature["status"] == "fallback"]
    if fallbacks:
        lines += md_table(("模型", "白名单项", "原因"), fallbacks)
    lines += ["## 三模型生产闭环", "", "每个模型的长请求和固定 50 题在独立闭环中验收。这些观测从下方计时数据中排除。"]
    lines += md_table(("基线", "模型", "实际输入 token", "Decode 实传字节/覆盖 rank", "D 本地缓存/重算 token", "正确/可评分/对照正确", "输出上限 本轮／历史", "正确率用途"), (
        (run["baseline"], NAMES[code], proof["prompt_tokens"], f"{proof['rdma_bytes']:,}/{proof['rank_count']}",
         f"{proof['local_tokens']}/{proof['computed_tokens']}", f"{proof['correct']}/{proof['scoreable']}/{proof['minimum_correct']}",
         f"{proof.get('request_max_tokens', 4096):,}／4,096",
         "硬门槛" if proof.get("accuracy_gate", True) else "仅报告")
        for run in rounds for code, proof in run["quality"].items()))
    if any(proof.get("request_max_tokens", 4096) != 4096 for run in rounds for proof in run["quality"].values()):
        lines += ["Kimi 的历史参考采用 4,096 输出 token 上限。B2 和 B1 使用同一锁定上限，历史分数仅作同题参照。"]
    return lines


def direct_configuration_text(rounds):
    settings = []
    for run in (r for r in rounds if r["stage"] == "S1"):
        for role, collections in run["worker_settings"].items():
            for collection, workers in collections.items():
                for code, worker in workers.items():
                    engine = worker["engine"]
                    settings.append((run["baseline"], role, NAMES[code],
                                     "Store" if collection == "store_workers" else "SafeTensors",
                                     worker["image_id"],
                                     f"{engine['tensor_parallel_size']}/{engine['data_parallel_size'] or 1}/"
                                     f"{int(bool(engine['enable_expert_parallel']))}/{engine['pipeline_parallel_size']}",
                                     engine["max_model_len"], engine["max_num_batched_tokens"],
                                     engine["gpu_memory_utilization"], engine["kv_cache_dtype"] or "null",
                                     f"{engine['enable_prefix_caching']}/{cuda_graph_enabled(engine)}"))
    lines = ["", DIRECT_CONFIG_SECTION, "", "配置来自各轮 P/D 派发计划，计划与可回读的 Worker 原件见证据索引。"
             "单独的并发触顶、JIT 命中率和逐请求 Graph 回放均为未观测。"]
    lines += md_table(("基线", "角色", "模型", "启动路径", "镜像 ID", "TP/DP/EP/PP", "上下文上限", "批 token",
                       "GPU 预算比例", "KV dtype", "Prefix/Graph"), settings)
    lines += md_table(("基线", "轮次", "协议 KV-L3"), (
        (run["baseline"], run["stage"], "未接入" if run["setup"].get("kv_l3", {}).get("status") == "not_connected" else "null")
        for run in rounds))
    lines += ["## 补充验收观测", "", "独立 32K 请求和固定 50 题的结果为未观测（`null`）。"
              "S1 金标和跨机 KV 按本轮逐段回执统计。"]
    return lines


def nvme_configuration_text(rounds):
    settings = []
    for run in rounds:
        for role, collections in run["worker_settings"].items():
            for collection, workers in collections.items():
                for code, worker in workers.items():
                    if run["baseline"] == "B1" and collection == "workers" and code != B2_SEQUENCES[run["stage"]][0]:
                        continue
                    engine = worker["engine"]
                    label = "B2 混合" if run.get("medium") == "mixed" else run["baseline"]
                    settings.append((label, run["stage"], ROLES[role], role, NAMES[code],
                                     worker["store"] or worker["checkpoint"], worker["image_id"], worker["transport"],
                                     engine["tensor_parallel_size"], engine["data_parallel_size"] or 1,
                                     engine["gpu_memory_utilization"], engine["max_model_len"],
                                     engine["max_num_batched_tokens"], cuda_graph_enabled(engine)))
    return ["", DIRECT_CONFIG_SECTION, ""] + md_table(
        ("基线", "序列", "宿主机", "角色", "模型", "实际权重源", "镜像", "KV connector",
         "TP", "DP", "显存比例", "上下文", "批 token", "Graph"), settings)


def recovery_breakdown(rows):
    for row in rows:
        total = elapsed(row["target_begin_ns"], row["first_correct_ns"])
        response = row["serve_to_correct_response_s"]
        weight_metric = "checkpoint_reload_s" if row["action"] == "wake_checkpoint_same_worker" else "weights_s"
        for role in ROLES:
            weight, allocation = (row[f"{role}_{key}"] for key in (weight_metric, "gpu_kv_alloc_s"))
            known = weight is not None and allocation is not None
            remainder = total - math.fsum([weight, allocation, response]) if known else None
            require(remainder is None or remainder >= -1e-9,
                    "worker phases exceed target recovery interval")
            yield dict(run_id=row["run_id"], baseline=row["baseline"], sequence=row["sequence"],
                       segment=row["segment"], role=role, model=row["model"], old_model=row["old_model"],
                       medium=row.get("medium", "nvme"), action=row["action"],
                       measurement="switch" if row["segment"] else "cold_start",
                       target_begin_ns=row["target_begin_ns"], first_correct_ns=row["first_correct_ns"],
                       recovery_s=total, weight_metric=weight_metric, weights_s=weight, gpu_kv_alloc_s=allocation,
                       serve_to_correct_response_s=response,
                       worker_start_and_link_remaining_s=max(0, remainder) if known else None)


def report_text(index, rows, chart=None):
    rounds = index["runs"]
    direct = index.get("qualification") == DIRECT_QUALIFICATION
    formal = [run for run in rounds if run["stage"] != "CLOSURE"]
    capacity = index.get("host_kv_capacity_gib", 813)
    nvme = index.get("scope") == "nvme-series"
    sequences = formal_sequences(index.get("scope"), capacity)
    n = len(sequences)
    scope_note = "S1 每个位置现有一对观测。S2、S3 尚待采集。" if n == 1 else "S1、S2、S3 每个位置现有一对观测。"
    pool_note = "384 GiB 档逐轮核验 P 端全部锁页，D 端 Host KV 为 0。" if capacity == 384 else ""
    title_suffix = " · S1" if n == 1 else ""
    lines = [f"# v7 三模型 1P+1D 切换验收 · {capacity} GiB 首批{title_suffix}", "",
             f"prefill-node 为 Prefill 与 Router，decode-node 为 Decode。两端各 8 张 H20，P 端常驻 {capacity} GiB Host KV。"
             "B2 首次从 SafeTensors 冷读，回访在原 Worker 唤醒 Sleep L2 并重载。"
             "B1 正式序列首段同样为 SafeTensors 冷读，随后六段由双机各自 864 GiB Store 恢复到新 Worker。", "",
             "## 验收结论", "",
             f"B2 与 B1 各验收 {n} 个首段、{6*n} 个切换和 {7*n}/{7*n} 金标。各基线 {4*n} 个回访的同一请求均从 P 端 Host KV 搬回 512 token，"
             "再由 P→D NIXL 实传，D 端本地缓存及本地重算均为 0。每轮完成双机 16 卡至少 60 秒共同归零。", ""]
    if direct and n == 1:
        switch_totals = {baseline: math.fsum(row["total_s"] for row in rows
                                            if row["baseline"] == baseline and row["segment"])
                         for baseline in ("B1", "B2")}
        change = switch_totals["B1"] - switch_totals["B2"]
        lines += [f"S1 六次切换累计 B1 为 **{switch_totals['B1']:.3f} s**，B2 为 **{switch_totals['B2']:.3f} s**。"
                  f"B1 相对 B2 的差值为 **{change:+.3f} s（{change / switch_totals['B2']:+.1%}）**。"
                  "累计范围为第 2–7 段的 `T_total`，首段和建池在下表单列。", ""]
        if all(row[f"{role}_store_cache_state"] == "full_miss"
               for row in rows if row["baseline"] == "B1" and row["segment"] for role in ROLES):
            lines += ["B1 六次切换均为双端 Store 全未命中。对比反映本轮的未命中恢复与 Sleep L2 路径。", ""]
        lines += ["S1 每个位置有一对观测。原始回执、派发配置和逐段复算见 [证据索引](evidence-index.json)。"]
    elif direct:
        lines += [scope_note + "首批每个段位各一对结果，主图扩样待完成。原始回执、派发配置和逐段复算见 [证据索引](evidence-index.json)。"]
    else:
        lines += [scope_note + pool_note + "常规独立重复 n≥3、"
                  "同机同序列同段位交替配对 n≥5 仍待验收。1,750 GiB/节点门槛按每轮实测单列。", "",
                  f"配置锁 SHA-256 `{index['configuration_lock']['sha256']}`。原始回执与复算定位见 [证据索引](evidence-index.json)。"]
    if chart:
        lines += ["", f"![{CHART_ALT}]({chart})"]
    if nvme:
        lines += ["", NVME_COMPARE_SECTION, "",
                  "主样本使用本地 NVMe 与 No-Preheat。持久 JIT 可以复用，Sleep L2 回访自然留下的页缓存照实记录。"
                  "差值为目标减参照，负值表示目标更短。混合介质 B2 S3 的采样未通过，配对 n=0。", ""]
        lines += md_table(("参照 → 目标", "序列", "段", "模型", "n", "参照 T_total s", "目标 T_total s", "差值 s"), (
            (("混合 B2" if r["reference"] == "mixed" else "NVMe B2") + " → NVMe " + r["target"],
             r["sequence"], r["segment"] + 1, NAMES[r["model"]], r["n"], fmt(r["reference_total_s"]),
             fmt(r["target_total_s"]), fmt(r["delta_total_s"])) for r in index["comparisons"]))
        lines += ["", "[同段位 CSV](paired-comparisons.csv) 同时保留 T_net 和两侧 run ID。", ""]
        lines += nvme_configuration_text([*rounds, *index["mixed_b2_runs"]])
        lines += ["## 论文作图附表", "",
                  f"- [拉起前待机驻留]({STANDBY_CSV}) 使用目标拉起前释放门控内的最后有效内存采样，以及门控原件中的八卡 HBM。"
                  "两者各保留时间戳。跨机时钟或采样窗口不足时，RAM 和 Worker 列保留缺测。睡眠 Worker 数由生命周期与存活容器共同核对。",
                  f"- [纯恢复时间拆解]({RECOVERY_CSV}) 从目标拉起到首个正确完整响应。双端各列本机权重与 KV 分配，"
                  "与同一控制器墙钟对照。剩余项含启动、建链、初始化和等待对端的时间，双端行不可相加。", ""]
    else:
        lines += direct_configuration_text(rounds) if direct else locked_configuration_text(index["config"], rounds)
    lines += ["## 常驻池准备", "", "B1 的 P 端依次启动 LMCache 和 Store，D 端 Store 可与 P 端准备并行。准备墙钟取 P 控制器实测。"]
    lines += md_table(("基线", "序列", "P LMCache s", "P Store s", "D Store s", "准备墙钟 s", "P Host KV 注册 GiB", "Store P/D 注册 GiB"), (
        (r["baseline"], r["stage"], *(fmt(r["setup"].get(k)) for k in ("P_lmcache_s", "P_store_s", "D_store_s", "wall_s")),
         fmt(r["setup"]["host_kv_registered_pinned_bytes"], GIB),
         "/".join(fmt((r["memory"]["weight_store_registered_pinned_bytes"] or {}).get(role), GIB) for role in ROLES))
        for r in formal))
    lines += ["## 表 E2 · 首段独立冷启", "", "首段从 P 发出启动指令计至控制器收到 Router 转发的首个正确完整响应。两端的冷页准入随原件索引保留。"]
    lines += md_table(("基线", "序列", "模型", "T_total s", "T_net s"), (
        (r["baseline"], r["sequence"], NAMES[r["model"]], fmt(r["total_s"]), fmt(r["net_s"])) for r in rows if not r["segment"]))
    lines += ["## 表 E3 · 正式切换", "", "T_total 为切换指令至首个正确完整响应。T_net 仅扣可证实为人为观察且阻塞后续启动的时间。"
              + ("" if nvme else "本批无此类可扣时间，")
              + "必要释放与无法归因的门禁时间保留。轮末共同归零位于切换窗外。第 1 段是上表的首段。"]
    switches = [row for row in rows if row["segment"]]
    lines += md_table(("基线", "序列", "段", "源模型 → 目标模型", "T_total s", "T_net s", "Host KV token", "P/D Store 状态"), (
        (r["baseline"], r["sequence"], r["segment"] + 1, f"{NAMES[r['old_model']]} → {NAMES[r['model']]}", fmt(r["total_s"]),
         fmt(r["net_s"]), r["host_hit_tokens"], "/".join(r[f"{role}_store_cache_state"] or "null" for role in ROLES))
        for r in switches))
    lines += ["### B1 按双端 Store 状态分组", "", "整段切换时间只在相同 P/D 命中组合内汇总。Store 读入字节按原生文件读取完成记录。"
              "该字段描述进入 Store 的权重 payload，底层物理介质实际读取字节需额外取证。"]
    groups = defaultdict(list)
    b2_positions = {(row["sequence"], row["segment"]): row for row in switches if row["baseline"] == "B2"}
    for row in switches:
        if row["baseline"] == "B1":
            paired = b2_positions[(row["sequence"], row["segment"])]
            require((row["old_model"], row["model"]) == (paired["old_model"], paired["model"]),
                    "B1 and B2 have different model transitions at the same position")
            groups[tuple(row[f"{role}_store_cache_state"] for role in ROLES)].append((row, paired))
    lines += md_table(("P/D Store 状态", "有效位置 n", "B1 T_net 中位数 s", "同位置 B2 T_net 中位数 s", "逐对差 B1−B2 中位数 s",
                       "P/D 命中字节合计 GiB", "P/D 读入字节合计 GiB"), (
        ("/".join(pair), len(group), fmt(median(r["net_s"] for r, _ in group)), fmt(median(p["net_s"] for _, p in group)),
         fmt(median(r["net_s"] - p["net_s"] for r, p in group)),
         "/".join(fmt(sum(r[f"{role}_store_hit_bytes"] for r, _ in group), GIB) for role in ROLES),
         "/".join(fmt(sum(r[f"{role}_store_file_read_bytes"] for r, _ in group), GIB) for role in ROLES))
        for pair, group in sorted(groups.items())))
    lines += ["分组差值由同序列同段位逐对计算。每个位置只有一对结果，权重加载路径、引擎与数据介质差异随证据索引保留。"]
    lines += ["## 表 E4 · 八 rank 端点与缺测", "",
              "[逐段 CSV](segments.csv) 分别列 P/D 权重准备、checkpoint 重载、显存探测包络与 rank 最大值、GPU KV 分配、"
              "可服务及正确响应。三段门禁归因也在 CSV 中单列。缺完整原生端点或该路径无此阶段时，保留 `null`。"]
    stage_cols = ("weights_s", "gpu_memory_probe_s", "gpu_kv_alloc_s", "kv_registration_s", "graph_capture_s",
                  "graph_capture_after_first_response_s")
    lines += md_table(("基线", "阶段（有端点/正式段数）", "P", "D"), (
        (b, k, *(f"{sum(row[f'{role}_{k}'] is not None for row in subset)}/{len(subset)}" for role in ROLES))
        for b in ("B1", "B2") for subset in ([r for r in rows if r["baseline"] == b],) for k in stage_cols))
    lines += md_table(("基线", "序列/段", "目标", "旧 Worker 退出 P/D s", "权重准备 P/D s", "显存探测 P/D s",
                       "GPU KV 分配 P/D s", "切换到可服务 s", "可服务到正确响应 s"), (
        (row["baseline"], f"{row['sequence']}/{row['segment'] + 1}", NAMES[row["model"]],
         *(per_role(row, field) for field in ("old_worker_stop_s", "weights_s", "gpu_memory_probe_s", "gpu_kv_alloc_s")),
         fmt(row["route_ready_s"]), fmt(row["serve_to_correct_response_s"])) for row in rows))
    lines += ["## 双机 1 Hz 内存与释放", "", "整机占用为 MemTotal − MemAvailable。容器 cgroup 三列与宿主机字段使用同一台节点的同一峰值样本。"
              "集群合计使用 P/D 共同采样槽。没有两端原始数据时保留 `null`，两个节点的独立峰值无法直接相加。"]
    lines += md_table(("基线", "序列", "角色", "峰值 UTC", "峰值 GiB", "最低可用 GiB", "1 Hz 样本", *HOST_FIELDS), (
        (r["baseline"], r["stage"], role, clock_text(n["peak_wall_ns"]), fmt(n["used_bytes"], GIB),
         fmt(n["min_available_bytes"], GIB), n["samples"], *(fmt(n["fields"][field], GIB) for field in HOST_FIELDS))
        for r in formal for role, n in r["memory"]["nodes"].items()))
    lines += md_table(("基线", "序列", "角色", "活跃容器", "current GiB", "anon+shmem GiB", "file−shmem GiB"), (
        (r["baseline"], r["stage"], role, c["service"], *(fmt(c[k], GIB) for k in GROUP_FIELDS))
        for r in formal for role, n in r["memory"]["nodes"].items() for c in n["containers"]))
    lines += md_table(("基线", "序列", "run ID", "配对槽峰值 GiB",
                       "P/D 整机峰值 GiB" if direct else "每节点 ≤1,750 GiB", "共同归零 s"), (
        (r["baseline"], r["stage"], r["run_id"], fmt((r["memory"]["cluster_peak"] or {}).get("used_bytes"), GIB),
         "/".join(fmt(r["memory"]["nodes"][role]["used_bytes"], GIB) for role in ROLES) if direct else
         ("通过" if r["memory"]["within_1750_gib_per_host"] else "超出"), fmt(r["common_zero_seconds"])) for r in formal))
    lines += ["### 待命、恢复与服务阶段峰值", "",
              "待命期从双端常驻池就绪计至首段派发。恢复期从每段派发计至 Router 可服务，含首段启动。"
              "服务期从可服务计至控制器收到首个金标。三类边界都取 P 单调时钟。段间空窗按原采样窗留在整轮峰值，轮末共同归零另列。", "",
              "P 仅纳入完整采样窗。D 仅采用两端共槽且通过时钟检查的完整样本，其采样窗与保守时钟余量均须落在对应阶段的 P 壁钟包络内。"
              "集群相加使用同一合格槽的 P/D 值。实际采样时点、差值及每个峰值的宿主机字节字段见证据索引。"
              "缺原始轨迹、时钟或合格样本时，相应峰值保留 `null`。"]
    phase_rows = []
    for run in formal:
        phase_audit = run["memory"].get("by_phase", {}).get("phases", {})
        for key, title in MEMORY_PHASES.items():
            stats = phase_audit.get(key, {})
            peaks = {role: stats.get("node_peaks", {}).get(role) or {} for role in ROLES}
            counts = stats.get("complete_samples", {})
            cluster = stats.get("cluster_peak") or {}
            file_peaks = ["/".join(fmt(peaks[role].get("fields", {}).get(field), GIB) for role in ROLES)
                          for field in ("Active(file)", "Inactive(file)")]
            phase_rows.append((run["baseline"], run["stage"], title,
                               *(fmt(peaks[role].get("used_bytes"), GIB) for role in ROLES),
                               fmt(cluster.get("used_bytes"), GIB),
                               "/".join(str(counts[key]) if counts.get(key) is not None else "null" for key in (*ROLES, "paired")),
                               *file_peaks))
    lines += md_table(("基线", "序列", "阶段", "P 峰 GiB", "D 峰 GiB", "集群同槽峰 GiB", "P/D/配对完整样本",
                       "节点峰时 Active(file) P/D GiB", "节点峰时 Inactive(file) P/D GiB"), phase_rows)
    lines += ["## 磁盘介质、镜像与持久化 JIT", "", "镜像体积按 Docker 报告的每个镜像逻辑体积单列。共享层明细在原生账本保留，镜像体积无法直接相加。"
              "权重 Store 与 JIT 实际分配在各类别内按设备及 inode 去重。启动器未归档运行期磁盘账本时，已核验的补采单列为清场后回读，缺测保留 `null`。"]
    disk_rows, image_rows = [], []
    for run in formal:
        disk = run["disk_ledger"]
        if not disk:
            disk_rows.append((run["baseline"], run["stage"], "P/D", "null", "null", "null", "null", "null"))
            continue
        basis = "运行期" if disk["timing_basis"] == "in_run" else "清场后回读"
        for role, ledger in disk["roles"].items():
            for category, paths in ledger["paths"].items():
                for path in paths:
                    disk_rows.append((run["baseline"], run["stage"], role, basis, category, "/".join(path["models"]),
                                      path["filesystem"], fmt(path.get("unique_inode_allocated_bytes"), GIB)))
            for image in ledger["images"]:
                image_rows.append((run["baseline"], run["stage"], role, basis, image["image_id"],
                                   fmt(image["docker_inspect_size_bytes"], GIB)))
    lines += md_table(("基线", "序列", "角色", "采样时点", "用途", "模型", "文件系统", "实配 GiB"), disk_rows)
    lines += md_table(("基线", "序列", "角色", "采样时点", "镜像 ID", "逻辑 GiB"), image_rows)
    if direct:
        lines += ["逐段 CSV 保留已回读的 JIT 缓存前后字节，原生命中率未观测时保留 `null`。"]
    else:
        lines += ["阶段 A 已核对各模型 JIT 缓存工件的真实读取。证据索引区分阶段 A 目录与正式配置目录。"
                  "正式轮是否复用已有文件依同轮启动清单核对，缺少原生命中分子、分母时保留 `null`。"]
        lines += md_table(("模型", "角色", "阶段 A JIT 目录与正式轮一致", "阶段 A 实读已有编译工件", "阶段 A 原生命中率"), (
            (NAMES[code], role,
             ("是" if cfg["jit"]["qualification_cache_path"] == cfg["jit"]["formal_cache_path"] else "否")
             if "qualification_cache_path" in cfg["jit"] else "null",
             cfg["jit"]["verified_compiled_reads"], fmt(cfg["jit"]["native_hit_rate"]))
            for code, model in index["config"].items() for role, cfg in model["roles"].items()))
    if index["listed_failed_attempts"]:
        lines += ["", "## 已纳入索引的失败轮"]
        lines += md_table(("run ID", "失败记录"), ((row["run_id"], row["errors"]) for row in index["listed_failed_attempts"]))
    lines += ["", "[逐段数据](segments.csv) · [证据索引](evidence-index.json)", ""]
    return "\n".join(lines)


def plot_sequence(rows, path, capacity, sequences):
    import matplotlib

    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    colors = {"B1": "#28666E", "B2": "#955E42"}
    fig, panels = plt.subplots(2, len(sequences), figsize=(max(7.8, 5.2 * len(sequences)), 8.2),
                               layout="constrained", height_ratios=(1, 1.8), sharey="row", squeeze=False)
    model = {"K": "Kimi", "G": "GLM", "D": "V4"}
    for n, seq in enumerate(sequences):
        warm, switch = panels[0, n], panels[1, n]
        codes = B2_SEQUENCES[seq]
        for i, baseline in enumerate(colors):
            selected = [r for r in rows if r["sequence"] == seq and r["baseline"] == baseline]
            warm.bar(i, selected[0]["total_s"], .58, color=colors[baseline], label=baseline)
            switch.plot(range(2, 8), [r["net_s"] for r in selected[1:]], marker="s" if i == 0 else "o",
                        linestyle="-" if i == 0 else "--", lw=2.2 if i == 0 else 1.5, label=baseline,
                        color=colors[baseline], markerfacecolor=colors[baseline] if i == 0 else "white")
        warm.set_title(f"{seq} · {model[codes[0]]} cold start")
        warm.set_xticks([0, 1], list(colors))
        switch.set_title(f"{seq} · switches 2–7")
        switch.set_xticks(range(2, 8), [f"{i + 2}\n{model[a]}→{model[b]}" for i, (a, b) in enumerate(zip(codes, codes[1:]))],
                          fontsize=9)
        for axis in (warm, switch):
            axis.grid(axis="y", alpha=.22)
            axis.set_axisbelow(True)
            axis.spines[["right", "top"]].set_visible(False)
    panels[0, 0].set_ylim(0, 1.10 * max(row["total_s"] for row in rows if not row["segment"]))
    panels[1, 0].set_ylim(0, 1.10 * max(row["net_s"] for row in rows if row["segment"]))
    panels[0, 0].set_ylabel("Cold start · T_total (s)")
    panels[1, 0].set_ylabel("Switch · T_net (s)")
    panels[1, 0].legend(frameon=False)
    fig.suptitle(f"v7 1P+1D · {capacity} GiB · one accepted round per baseline and sequence", fontsize=16)
    fig.savefig(path, dpi=180, facecolor="white")
    plt.close(fig)


def write_report(out, index, rows, include_plot):
    capacity = index.get("host_kv_capacity_gib", 813)
    sequences = formal_sequences(index.get("scope"), capacity)
    out.mkdir(exist_ok=False)
    csv_path = out / "segments.csv"
    with csv_path.open("x", encoding="utf-8", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows({k: "null" if v is None else v for k, v in row.items()} for row in rows)
    chart = None
    outputs = [csv_path]
    if index.get("scope") == "nvme-series":
        standby = [row | {"evidence": row["evidence"]["path"] if row["evidence"] else None,
                          "medium": run.get("medium", "nvme")}
                   for run in (*index["runs"], *index["mixed_b2_runs"])
                   for row in run["memory"]["standby_samples"]]
        recovery = [*recovery_breakdown(rows), *index["mixed_b2_recovery"]]
        for name, table in (("paired-comparisons.csv", index["comparisons"]), (STANDBY_CSV, standby),
                            (RECOVERY_CSV, recovery)):
            output = out / name
            with output.open("x", encoding="utf-8", newline="") as stream:
                writer = csv.DictWriter(stream, fieldnames=list(table[0]))
                writer.writeheader()
                writer.writerows({k: "null" if v is None else v for k, v in row.items()} for row in table)
            outputs.append(output)
    if include_plot:
        chart = CHART_NAME
        plot_sequence(rows, out / chart, capacity, sequences)
        outputs.append(out / chart)
    report = out / (S1_REPORT_NAME if len(sequences) == 1 else REPORT_NAME)
    report.write_text(report_text(index, rows, chart), encoding="utf-8")
    outputs.append(report)
    index["derived_artifacts"] = {path.name: dict(bytes=path.stat().st_size, sha256=sha256(path.read_bytes()).hexdigest())
                                  for path in outputs}
    (out / "evidence-index.json").write_text(json.dumps(index, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def copy_with_plot(source, out):
    index = read(source / "evidence-index.json")
    capacity = index.get("host_kv_capacity_gib", 813)
    nvme = index.get("scope") == "nvme-series"
    schema = "1p1d-v7-nvme-series" if nvme else "1p1d-v7-first-batch"
    require(index.get("schema") == schema and index.get("passed") is True
            and capacity in (813, 384),
            "plotting requires an accepted evidence index")
    sequences = formal_sequences(index.get("scope"), capacity)
    report_name = S1_REPORT_NAME if len(sequences) == 1 else REPORT_NAME
    files = index["derived_artifacts"]
    tables = ["segments.csv"]
    if nvme:
        tables.extend(("paired-comparisons.csv", STANDBY_CSV, RECOVERY_CSV))
    required = {report_name, *tables}
    has_chart = CHART_NAME in files
    require(set(files) == required | ({CHART_NAME} if has_chart else set()),
            "select a published data bundle with the expected report and CSVs")
    csv_source, report_source = (source / name for name in ("segments.csv", report_name))
    for name in files:
        path = source / name
        require(path.stat().st_size == files[path.name]["bytes"]
                and sha256(path.read_bytes()).hexdigest() == files[path.name]["sha256"],
                f"plot input changed: {path.name}")
    with csv_source.open(encoding="utf-8", newline="") as stream:
        rows = [dict(baseline=row["baseline"], sequence=row["sequence"], segment=int(row["segment"]),
                     model=row["model"], total_s=float(row["total_s"]), net_s=float(row["net_s"]))
                for row in csv.DictReader(stream)]
    expected = {(baseline, seq, n, code) for baseline in ("B1", "B2")
                for seq in sequences for n, code in enumerate(B2_SEQUENCES[seq])}
    require(len(rows) == len(expected)
            and {(r["baseline"], r["sequence"], r["segment"], r["model"]) for r in rows} == expected
            and all(math.isfinite(r["total_s"]) and 0 < r["net_s"] <= r["total_s"] for r in rows),
            "plot input lacks the accepted finite formal duration rows")
    rows.sort(key=lambda row: (row["baseline"], row["sequence"], row["segment"]))
    report = report_source.read_text(encoding="utf-8")
    anchor = DIRECT_CONFIG_SECTION if index.get("qualification") == DIRECT_QUALIFICATION else CONFIG_SECTION
    if nvme:
        anchor = NVME_COMPARE_SECTION
    chart = f"![{CHART_ALT}]({CHART_NAME})"
    require(report.count(anchor) == 1
            and report.count(chart) == int(has_chart), "unexpected report chart anchor")
    out.mkdir(exist_ok=False)
    for name in tables:
        (out / name).write_bytes((source / name).read_bytes())
    if has_chart:
        (out / report_name).write_bytes(report_source.read_bytes())
    else:
        (out / report_name).write_text(report.replace(anchor, f"{chart}\n\n{anchor}", 1),
                                       encoding="utf-8", newline="\n")
    plot_sequence(rows, out / CHART_NAME, capacity, sequences)
    for name in (report_name, CHART_NAME):
        data = (out / name).read_bytes()
        files[name] = dict(bytes=len(data), sha256=sha256(data).hexdigest())
    (out / "evidence-index.json").write_text(json.dumps(index, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--b1", type=Path, help="B1 first-batch receipt or direct S1 result on Prefill")
    cli.add_argument("--b2", type=Path, help="B2 first-batch receipt or direct S1 result on Prefill")
    cli.add_argument("--mixed-b2", action="append", default=[], type=Path, help="accepted mixed-medium B2 S1 or S2 receipt")
    cli.add_argument("--plot-from", type=Path, help="verify a published data bundle and regenerate its chart offline")
    cli.add_argument("--out", type=Path, help="new output directory for a report or chart bundle")
    cli.add_argument("--decode-files-from", choices=("required", "with-startup"),
                     help="print relative Decode rsync paths from one or both fully accepted batches")
    cli.add_argument("--decode-runs", type=Path, help="read-only Decode runs mirror for raw 1 Hz and Store evidence")
    cli.add_argument("--failure", action="append", default=[], type=Path, help="optional preserved failed run receipt")
    cli.add_argument("--concurrency-audit", action="append", default=[], type=Path,
                     help="optional replay of the locked probe's original HTTP and scheduler evidence")
    cli.add_argument("--b2-disk-readback", action="append", default=[], type=Path,
                     help="optional per-run B2 inventory collected after that run's release")
    cli.add_argument("--plot", action="store_true", help="render PNG using Matplotlib")
    args = cli.parse_args()
    if args.decode_files_from is not None:
        if (args.b1 is None and args.b2 is None) or any((args.out, args.plot_from, args.decode_runs, args.failure,
                                                        args.concurrency_audit, args.b2_disk_readback, args.plot)):
            cli.error("--decode-files-from needs --b1 or --b2 and takes no report or plot options")
        print("\n".join(decode_files_from(args.b1, args.b2, startup=args.decode_files_from == "with-startup",
                                          mixed_b2=args.mixed_b2)))
        return
    if args.out is None:
        cli.error("--out is required when rendering a report or chart bundle")
    require(not args.out.exists(), "output directory already exists")
    if args.plot_from is not None:
        if args.b1 or args.b2 or args.decode_runs or args.failure or args.concurrency_audit or args.b2_disk_readback or args.mixed_b2 or args.plot:
            cli.error("--plot-from cannot be combined with raw receipt rendering options")
        copy_with_plot(args.plot_from.resolve(strict=True), args.out)
        return
    if args.b1 is None or args.b2 is None:
        cli.error("--b1 and --b2 are required when building a new report from receipts")
    index, rows = audit_campaign(args.b1.resolve(strict=True), args.b2.resolve(strict=True), args.decode_runs,
                                 args.failure, args.concurrency_audit, args.b2_disk_readback, args.mixed_b2)
    write_report(args.out, index, rows, args.plot)


if __name__ == "__main__":
    main()
