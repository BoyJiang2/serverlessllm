"""Bind the v7 cache-only candidate to a fresh inherited B2 probe plan.

The v6 round wire protocol is kept for this diagnostic. The run identity
contains V7A, and the probe is never counted in the v6 or v7 formal reports.
"""
import argparse
from copy import deepcopy
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import socket

from v7_prepare import CACHE_MOUNT, CONTEXT_TARGET, candidate, long_request, read

RUN_RE = re.compile(r"PD-V6-B2-V7A-JIT-[KGD]-C[12]-\d{8}T\d{6}Z")
GRAPH_RE = re.compile(r"PD-V6-B2-V7A-GRAPH-[KGD]-C1-\d{8}T\d{6}Z")
PREFIX_RE = re.compile(r"PD-V6-B2-V7A-PREFIX-[KGD]-C1-\d{8}T\d{6}Z")
CONTEXT_RE = re.compile(r"PD-V6-B2-V7A-CONTEXT-[KGD]-C1(?:-(?P<dynamic_kv>KV72|KV88|KV90|KV86P88|KV84P88|KV81P88|KV81P85))?(?:-L(?P<context_len>[1-9]\d{4,5}))?-\d{8}T\d{6}Z")
DYNAMIC_KV_RATIOS = {"KV72": .72, "KV88": .88, "KV90": .90}
V4_SPLIT_BUDGETS = {"KV86P88": (.86, .88), "KV84P88": (.84, .88),
                    "KV81P88": (.81, .88), "KV81P85": (.81, .85)}
MEMORY_RE = re.compile(r"PD-V6-B2-V7A-MEMORY-[KGD]-C1-\d{8}T\d{6}Z")
BATCH_RE = re.compile(r"PD-V6-B2-V7A-BATCH-[KGD]-C1(?:-(?P<dynamic_kv>KV72|KV90))?-\d{8}T\d{6}Z")
PARSERS_RE = re.compile(r"PD-V6-B2-V7A-PARSERS-K-C1-\d{8}T\d{6}Z")
EAGLE_RE = re.compile(r"PD-V6-B2-V7A-EAGLE-K-C1(?:-(?P<dynamic_kv>KV72))?-\d{8}T\d{6}Z")
CONCURRENCY_RE = re.compile(r"PD-V6-B2-V7A-CONCURRENCY-[KGD]-C1(?:-(?P<dynamic_kv>KV72|KV88|KV90))?-\d{8}T\d{6}Z")
PROBES = (RUN_RE, GRAPH_RE, PREFIX_RE, CONTEXT_RE, MEMORY_RE, BATCH_RE, PARSERS_RE, EAGLE_RE, CONCURRENCY_RE)
TAG = "v7-stage-a-cache-only"


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def model_dynamic_budget_tags(code):
    return ("KV88", "KV90", *V4_SPLIT_BUDGETS) if code == "D" else ("KV72",)


def dynamic_budget(tag, role):
    if tag in V4_SPLIT_BUDGETS:
        return V4_SPLIT_BUDGETS[tag][0 if role == "P" else 1]
    return DYNAMIC_KV_RATIOS[tag]


def v4_split_budget_tag(run):
    match = CONTEXT_RE.fullmatch(run)
    if match and "-CONTEXT-D-" in run and match["dynamic_kv"] in V4_SPLIT_BUDGETS:
        return match["dynamic_kv"]
    return None


def bind_cache_probe(plan, bundle, source_pin):
    run = plan["run_id"]
    if not isinstance(run, str) or not any(pattern.fullmatch(run) for pattern in PROBES):
        raise ValueError("expected a fresh V7A diagnostic run ID")
    graph = GRAPH_RE.fullmatch(run) is not None
    prefix = PREFIX_RE.fullmatch(run) is not None
    context = CONTEXT_RE.fullmatch(run)
    dynamic_context = context is not None and context["dynamic_kv"] is not None
    memory = MEMORY_RE.fullmatch(run) is not None
    batch = BATCH_RE.fullmatch(run)
    parsers = PARSERS_RE.fullmatch(run) is not None
    eagle = EAGLE_RE.fullmatch(run)
    concurrency = CONCURRENCY_RE.fullmatch(run)
    budget_probe = context or batch or eagle or concurrency
    dynamic_kv = budget_probe["dynamic_kv"] if budget_probe else None
    role, code = plan["role"], plan["closure_model"]
    if (role not in {"P", "D"} or plan["baseline"] != "B2" or code not in {"K", "G", "D"} or
            run.split("-")[5] != code or set(plan["workers"]) != {code} or
            plan["weight_store_gib"] != 0 or plan["host_kv_gib"] != (813 if role == "P" else 0)):
        raise ValueError("v7 Stage A JIT requires one B2 model and the existing host-pool geometry")
    if dynamic_kv and dynamic_kv not in model_dynamic_budget_tags(code):
        raise ValueError("dynamic probe budget differs from the model-specific v7 budget")
    old = plan["workers"][code]
    expected_id = f"{run}-{role}-{code}"
    if old["engine"]["kv_transfer_config"]["engine_id"] != expected_id or old["blockers"]:
        raise ValueError("fresh v6 worker-plan identity or prerequisites differ")
    if not re.fullmatch(r"[a-f0-9]{64}", source_pin):
        raise ValueError("supply the fixed v6 source manifest hash")
    overlay = bundle / "overlays" / f"kimi-nixl-{role}.py" if code == "K" else None
    inputs = [source_pin, digest(bundle / "overlays/phase-a.patch"), digest(overlay) if overlay else "-"]
    if graph:
        graph_worker = bundle / "overlays/v7-graph-worker.py"
        lookup = bundle / "overlays/v7_graph_trace.py"
        graph_trace = lookup if lookup.exists() else bundle / "v7_graph_trace.py"
        inputs.extend(digest(p) for p in (graph_worker, graph_trace))
    pin = hashlib.sha256(":".join(inputs).encode()).hexdigest()
    changes = tuple(name for enabled, name in (
        (graph, "graph"), (prefix, "prefix-cache"), (context, "context"),
        (memory or dynamic_kv, "memory"), (batch, "batched-tokens"), (parsers, "parsers"),
        (eagle and role == "D", "eagle3"),
        (concurrency, "concurrency"),
    ) if enabled)
    context_len = int(context["context_len"]) if context and context["context_len"] else CONTEXT_TARGET
    budget = DYNAMIC_KV_RATIOS[dynamic_kv] if dynamic_kv else .72
    draft = candidate(plan, code, changes, pin, context_len=context_len, gpu_memory_utilization=budget)
    worker = draft["worker"]
    # Retain the live protocol identity and all v6 engine flags. The initial
    # comparison changes the JIT mount; Kimi uses the mandated four-rail base.
    engine = old["engine"].copy()
    kind = TAG
    if prefix:
        kind = "v7-stage-a-prefix-on"
        engine["enable_prefix_caching"] = True
    if context:
        kind = "v7-stage-a-long-context"
        engine["max_model_len"] = draft["engine_options"]["max_model_len"]
        fixture = f"{code}-long-32768.json"
        fixture_path = bundle / fixture
        if not fixture_path.is_file():
            fixture_path = bundle / "fixtures" / fixture
        sample, = read(fixture_path)
        long_request(sample, engine["served_model_name"][0], context_len)
    if memory or dynamic_kv:
        # 按 v7 显存预算计算 KV 容量，独立记录显式的上下文回退。
        kind = "v7-stage-a-long-context-dynamic-kv" if dynamic_context else "v7-stage-a-memory"
        engine["gpu_memory_utilization"] = draft["engine_options"]["gpu_memory_utilization"]
        engine.pop("kv_cache_memory_bytes")
    if batch:
        kind = "v7-stage-a-batched-tokens"
        engine["max_num_batched_tokens"] = draft["engine_options"]["max_num_batched_tokens"]
    if parsers:
        kind = "v7-stage-a-kimi-parsers"
        for option in ("reasoning_parser", "tool_call_parser", "enable_auto_tool_choice"):
            engine[option] = draft["engine_options"][option]
    if eagle:
        kind = "v7-stage-a-kimi-eagle3"
        if role == "D":
            engine["speculative_config"] = draft["engine_options"]["speculative_config"]
    if concurrency:
        kind = "v7-stage-a-concurrency"
        engine["max_num_seqs"] = draft["engine_options"]["max_num_seqs"]
    if graph:
        kind = "v7-stage-a-native-graph"
        engine["enforce_eager"] = False
        if role == "D":
            engine["compilation_config"] = draft["engine_options"]["compilation_config"]
        worker["environment"]["PD_V7_GRAPH_TRACE"] = "1"
        timing = [m for m in worker["mounts_ro"] if m["target"] == "/v6-timing/pd_cold_worker.py"]
        if len(timing) != 1:
            raise ValueError("expected one frozen TimedWorker source")
        timing[0]["source"] = str(graph_worker.resolve(strict=True))
        worker["cold_timing_sha256"]["pd_cold_worker.py"] = digest(graph_worker)
        worker["mounts_ro"].append(dict(source=str(graph_trace.resolve(strict=True)), target="/v6-timing/v7_graph_trace.py"))
    worker["engine"] = engine
    worker["blockers"] = old["blockers"].copy()
    if overlay:
        if not overlay.is_file():
            raise FileNotFoundError(overlay)
        found = [m for m in worker["mounts_ro"] if m["target"].endswith("/nixl/worker.py")]
        if len(found) != 1:
            raise ValueError("expected exactly one pinned Kimi NIXL Worker mount")
        found[0]["source"] = str(overlay.resolve())
    return plan | {
        "workers": {code: worker},
        "v7_probe": {
            "kind": kind, "model": code, "cycle": run.split("-")[6],
            "cache_key_sha256": draft["cache_key_sha256"], "overlay_fingerprint": pin,
            "expected_worker_id": expected_id,
            "cache_mount": worker["mounts_rw"][0],
        },
    }


def provision(role, mount, code, *, allow_create=False):
    role_name = {"P": "PREFILL", "D": "DECODE"}[role]
    expected_host = os.environ.get(f"SLLM_{role_name}_HOST")
    if not expected_host or socket.gethostname().split(".")[0] != expected_host:
        raise ValueError("cache provisioning must run on the matching physical role")
    root = Path(os.environ[f"SLLM_{role_name}_JIT_ROOT"])
    role_root = root / code
    source = Path(mount["source"])
    if (code not in {"K", "G", "D"} or mount["target"] != CACHE_MOUNT or source.parent != role_root
            or not re.fullmatch(r"[0-9a-f]{20}", source.name) or role_root.resolve(strict=True) != role_root):
        raise ValueError("persistent cache mount escapes its role/model directory")
    if source.is_symlink():
        raise ValueError("persistent cache source must not be a symlink")
    if allow_create:
        source.mkdir(exist_ok=True)
    if not source.is_dir() or source.resolve() != source:
        raise ValueError("missing or redirected persistent cache source")
    return str(source)


FORMAL_B2_RE = re.compile(r"PD-V6-B2-V7B-(S[123])-\d{8}T\d{6}Z")
B2_CLOSURE_RE = re.compile(r"PD-V6-B2-V7B-CLOSURE-\d{8}T\d{6}Z")
B1_PLAN_RE = re.compile(r"PD-V6-B1-V7C-(CLOSURE|S[123])-\d{8}T\d{6}Z")
B2_SEQUENCES = {"S1": "KGDGKDK", "S2": "GDKDGKG", "S3": "DKGKDGD"}
B1_CLOSURE_MODELS = "KGD"
B2_CANDIDATE = "candidate_pending_production_closure"
B2_AGENTS_SHA256 = "0b4a29b44894fc38ad657068245a2dfdfa5365e6cf7af30cfc380e5988b4986f"
R24_RUNTIME_ROOT = os.environ.get("SLLM_R24_RUNTIME_ROOT", "/archive/project/pd-v7-probe-runtime-20261128-r24-brick1")
R24_DP8_MATRIX_SHA256 = "85a68a7d72a65be45e1291c2889c2c53347ff1cff6d109d70662e37c812c23ef"
R24_DP8_NATIVE_PINS = {
    "engine_core": "04ecfd5e5742fa2b384ef854d73969897cf523d8620c61d807ba42d0d29e0108",
    "lifecycle": "b5f859fa2dcb95348b0e2e396ba811259c82caa165d608a1bf3033504d1e8890",
    "control_socket": "aca04a03ad49ca0b8ba6323ac89bf512c4c8d1fecbb31866b0631eaa27dbd9e2",
    "launcher": "dbbb43ac98bfa46f9c2df6112562d8e18a6d526bb95f86e59941401eeb4d881e",
    "launch_plan": "a68413d173b12d9e184083740a5239b10d2dee852c7ac481f2098aa13768c519",
}
R24_DP8_MODEL_PINS = {
    "K": {"scheduler": "d689fbfcd69d12386c7bcb8834808786398436f47374c430e410b8a087dd581a",
          "worker": "f2432ca7f6127a6b9404513fcadfcd6b368bfbbe29e5c423a8db7e440dee318a",
          "rails": "ef7273e57fc339c8acf8176b58c42f78823d0696997ae16946eeb89486e57a28"},
    "D": {"scheduler": "fcad6ab281a28634626ef60ea209cae0a7984c596d1362fdea3cf6600c1e6e09",
          "worker": "ddca4ae72cb55770eda4a6c819aba7f44b8f37fcb35fc99193eecc21207ef481",
          "rails": "fcf3f5a4148b495c6062c1e31e23de970a85418d25145467a9948c4d7fee7b49"},
}
GSM8K_REFERENCE_SHA256 = "9c1c780561160aa6e4960ab9e1e82e3a1aedaccd93568b34bd1a14cdaeb66515"
LONG_FIXTURE_SHA256 = {"K": "2c3c7d7ce91da9a55be0e67860b6b4520a6af98da44b390e09b4daad462e0bcd",
                       "G": "06208938c03a9cadd948c74f20f8b63b76726788a9ce2f70c90085dd602fbac0",
                       "D": "b812ced9c511e04a42ca248df903c334f017045d1b57c85823dd40eaf49b2552"}
LONG_RAW_FILES = frozenset(("fixture.json", "probe/request.json", "probe/response.json", "probe/D-metrics-before.prom",
                            "probe/D-metrics-after.prom", "probe/probe.json", "request-route.json",
                            "decode-read-native.log", "decode-read-ranks.json"))


def locked_b2_sequence(run_id):
    formal = FORMAL_B2_RE.fullmatch(run_id or "")
    if formal:
        return formal[1]
    if B2_CLOSURE_RE.fullmatch(run_id or ""):
        return "S1"
    return None


def formal_b2_lock_options(run_id, admission):
    if locked_b2_sequence(run_id) is None:
        return {}
    config = admission["v7_b2_config"]
    if config.get("direct_s1") is True and FORMAL_B2_RE.fullmatch(run_id):
        return {}
    path = Path(config["lock_path"])
    pin = config["lock_sha256"]
    if not path.is_absolute() or not re.fullmatch(r"[0-9a-f]{64}", pin):
        raise ValueError("formal B2 requires an absolute shared lock path and a SHA-256 pin")
    return dict(config_lock=path, config_lock_sha256=pin)


def formal_worker_options(run_id, admission):
    if not B1_PLAN_RE.fullmatch(run_id or ""):
        return formal_b2_lock_options(run_id, admission)
    config = admission["v7_b1_config"]
    if config.get("direct_s1") is True and B1_PLAN_RE.fullmatch(run_id)[1] in {"S1", "S2", "S3"}:
        return {}
    lock, handoff = (Path(config[key]) for key in ("lock_path", "b2_manifest_path"))
    pins = (config["lock_sha256"], config["b2_manifest_sha256"])
    if any(not path.is_absolute() or not re.fullmatch(r"[0-9a-f]{64}", pin) or digest(path) != pin
           for path, pin in zip((lock, handoff), pins, strict=True)):
        raise ValueError("formal B1 requires the same configuration lock and pinned B2 handoff")
    return dict(config_lock=lock, config_lock_sha256=pins[0], b2_receipts=handoff)


def load_b2_gsm8k_reference(path, pin):
    if not path.is_absolute():
        raise ValueError("production B2 requires an absolute fixed50 reference path")
    raw = path.read_bytes()
    return check_b2_gsm8k_reference(raw, pin), raw


def check_b2_gsm8k_reference(raw, pin):
    from v7_gsm8k import FIXTURE_SHA256

    if pin != GSM8K_REFERENCE_SHA256 or hashlib.sha256(raw).hexdigest() != pin:
        raise ValueError("fixed50 reference bytes differ from the approved pin")
    reference = json.loads(raw)
    names = {"K": "Kimi-K2.6", "G": "GLM-5.3", "D": "DeepSeek-V4-Pro"}
    if set(reference) != set(names):
        raise ValueError("fixed50 reference must cover the three named models")
    for code, model in names.items():
        sample = reference[code]
        rows = sample["rows"]
        if (sample["model"] != model or sample["fixture_sha256"] != FIXTURE_SHA256
                or sample["archive_complete"] is not True or sample["scoreable"] != 50
                or not sample["reference_run"] or not re.fullmatch(r"[a-f0-9]{64}", sample["capture_sha256"])
                or [row["question_id"] for row in rows] != [f"test-{i:04d}" for i in range(50)]
                or any(row["reason"] not in {"match", "mismatch"}
                       or row["correct"] is not (row["reason"] == "match") for row in rows)
                or sample["correct"] != sum(row["correct"] for row in rows)):
            raise ValueError(f"fixed50 reference lacks valid raw paired scores: {code}")
    return reference


def fixed50_output_limits(entry):
    limits = entry.get("max_tokens_by_model", dict.fromkeys("KGD", 4096))
    if (not isinstance(limits, dict) or set(limits) != set("KGD")
            or any(type(value) is not int for value in limits.values())
            or limits["K"] not in (4096, 8192) or limits["G"] != 4096 or limits["D"] != 4096):
        raise ValueError("invalid fixed50 output token limits")
    return limits


def resolve_b2_gsm8k(root, entry):
    ref = entry["reference"]
    raw = lock_record(root, ref, parse_json=False)
    reference = check_b2_gsm8k_reference(raw, ref["sha256"])
    thresholds = entry["minimum_correct"]
    if thresholds != {code: row["correct"] for code, row in reference.items()}:
        raise ValueError("fixed50 thresholds in the lock must match each native model reference")
    fixed50_output_limits(entry)
    return reference, raw, thresholds


def b2_gsm8k_from_lock(path, pin):
    path = path.resolve(strict=True)
    return resolve_b2_gsm8k(path.parent, lock_record(path.parent, dict(path=path.name, sha256=pin))["gsm8k"])


def b2_gsm8k_limits_from_lock(path, pin):
    path = path.resolve(strict=True)
    return fixed50_output_limits(lock_record(path.parent, dict(path=path.name, sha256=pin))["gsm8k"])


def verify_b2_production_quality(root, closure):
    from v7_gsm8k import FIXTURE_SHA256

    closure_run = closure["run_id"]
    ref = closure["gsm8k_reference"]
    accuracy_gate = ref.get("accuracy_gate", True)
    limits = fixed50_output_limits(ref)
    explicit_limits = "max_tokens_by_model" in ref
    reference, _ = load_b2_gsm8k_reference(root / "gsm8k/reference.json", ref["sha256"])
    if (type(accuracy_gate) is not bool or ref["path"] != "gsm8k/reference.json" or set(closure["models"]) != set("KGD")
            or ref["minimum_correct"] != {code: row["correct"] for code, row in reference.items()}):
        raise ValueError("formal B2 production closure must archive its fixed reference and three models")
    for code, row in closure["models"].items():
        index = B2_SEQUENCES["S1"].index(code)
        context_dir = f"{index:02d}-{code}/long-context"
        score_dir = f"gsm8k/{code}"
        if (row["context"]["path"] != f"{context_dir}/v7-long-context.json"
                or row["gsm8k"]["path"] != f"{score_dir}/qualification.json"):
            raise ValueError(f"formal B2 production evidence belongs to a different stage or model: {code}")
        context = lock_record(root, row["context"])
        gsm8k = lock_record(root, row["gsm8k"])
        transfer, paired = context["transfer"], gsm8k["paired"]
        if (context["passed"] is not True or context["request_id"] != f"{closure_run}-{index:02d}-{code}-long"
                or context["gold"] not in {"exact", "semantic"} or context["prompt_tokens"] < 32768 or context["rank_count"] != 8
                or transfer["external_tokens"] != context["prompt_tokens"] or not 0 < transfer["rdma_bytes"] < float("inf")
                or transfer["errors"] != 0 or transfer["computed_tokens"] != 0 or transfer["local_cache_tokens"] != 0
                or context["raw_sha256"]["fixture.json"] != LONG_FIXTURE_SHA256[code]
                or gsm8k["run_id"] != closure_run or gsm8k["model"] != code
                or gsm8k["fixture_sha256"] != FIXTURE_SHA256 or gsm8k["scoreable"] != 50
                or gsm8k.get("request_max_tokens", None if explicit_limits else 4096) != limits[code]
                or gsm8k["minimum_correct"] != reference[code]["correct"] or not 0 <= gsm8k["correct"] <= 50
                or gsm8k["passed"] is not (gsm8k["correct"] >= gsm8k["minimum_correct"])
                or (accuracy_gate and not gsm8k["passed"])
                or paired["reference_run"] != reference[code]["reference_run"]
                or paired["reference_capture_sha256"] != reference[code]["capture_sha256"]
                or sum(paired[k] for k in ("both_correct", "reference_only", "candidate_only", "both_wrong")) != 50
                or paired["both_correct"] + paired["candidate_only"] != gsm8k["correct"]
                or paired["both_correct"] + paired["reference_only"] != reference[code]["correct"]):
            raise ValueError(f"formal B2 production closure lacks verified 32K or GSM8K material: {code}")
        for directory, pins, expected in (
                (context_dir, context["raw_sha256"], LONG_RAW_FILES),
                (score_dir, gsm8k["raw_sha256"], {f"{i:02d}-{kind}.json" for i in range(50)
                                               for kind in ("request", "response")})):
            if set(pins) != expected:
                raise ValueError(f"formal B2 production raw archive is incomplete: {directory}")
            for path, pin in pins.items():
                request = explicit_limits and directory == score_dir and path.endswith("-request.json")
                raw = lock_record(root, dict(path=f"{directory}/{path}", sha256=pin), parse_json=request)
                if request and (raw["max_tokens"], raw["temperature"], raw["stream"]) != (limits[code], 0, False):
                    raise ValueError(f"fixed50 request budget or greedy settings differ: {directory}/{path}")
        lock_record(root, dict(path=f"{score_dir}/result.json", sha256=gsm8k["archived_result_sha256"]), parse_json=False)
        lock_record(root, dict(path="route-table.json", sha256=gsm8k["route_sha256"]), parse_json=False)


def require_formal_b2_closure(run_id, admission):
    """Verify the independent production closure before a timed sequence."""
    options = formal_b2_lock_options(run_id, admission)
    entry = admission["v7_b2_config"]["closure"]
    read_b2_production_closure(entry, options["config_lock"], options["config_lock_sha256"])
    return options, entry["sha256"]


def read_b2_production_closure(entry, lock_path, lock_sha256):
    path = Path(entry["path"])
    if not path.is_absolute() or path.name != "result.json" or not B2_CLOSURE_RE.fullmatch(path.parent.name):
        raise ValueError("formal B2 requires the canonical production closure result.json")
    root = path.parent.resolve(strict=True)
    closure = lock_record(root, dict(path="result.json", sha256=entry["sha256"]))
    if (closure["run_id"] != root.name or closure["protocol"] != "v7-b2-production-closure"
            or closure["passed"] is not True or closure["v7_config_lock_sha256"] != lock_sha256
            or closure["sequence"] != "S1"):
        raise ValueError("formal B2 requires the separate production closure on the same lock")
    verify_formal_b2_result(closure)
    verify_b2_production_quality(root, closure)
    _, _, thresholds = b2_gsm8k_from_lock(lock_path, lock_sha256)
    if (closure["gsm8k_reference"]["minimum_correct"] != thresholds
            or fixed50_output_limits(closure["gsm8k_reference"]) != b2_gsm8k_limits_from_lock(lock_path, lock_sha256)):
        raise ValueError("production closure fixed50 thresholds differ from the same lock")
    return closure


def verify_formal_b2_result(result):
    """Check the seven-segment acceptance from already verified native receipts."""
    return verify_formal_v7_result(result, "B2")


def verify_formal_b1_result(result):
    return verify_formal_v7_result(result, "B1")


def verify_formal_v7_result(result, baseline):
    from math import isfinite

    run_id = result["run_id"]
    segments = result["segments"]
    release, memory = result["release"], result["memory"]
    b1 = baseline == "B1"
    closure = b1 and result["protocol"] == "v7-b1-production-closure"
    codes = B1_CLOSURE_MODELS if closure else B2_SEQUENCES[result["sequence"]]
    if (result["errors"] or len(segments) != len(codes) or result["expected_segments"] != len(codes)
            or [row["model"] for row in segments] != list(codes)):
        raise ValueError(f"formal {baseline} requires all segments in frozen order")
    if (not memory or memory.get("passed") is not True or memory.get("run_id") != run_id
            or memory.get("attribution_complete") is not True):
        raise ValueError(f"formal {baseline} requires complete dual-host memory attribution")
    if (not release or release.get("passed") is not True or release.get("run_id") != run_id
            or release.get("handoff_eligible") is not True or not isfinite(release["common_zero_seconds"])
            or release["common_zero_seconds"] < 60):
        raise ValueError(f"formal {baseline} requires at least 60 seconds of joint dual-host release")
    pools = [result["host_kv_pool_container_id"]]
    if b1:
        stores = result["store_pool_container_ids"]
        if set(stores) != {"P", "D"}:
            raise ValueError("formal B1 requires Store pools on both hosts")
        pools.extend(stores.values())
    if len(set(pools)) != len(pools) or any(not re.fullmatch(r"[0-9a-f]{64}", cid or "") for cid in pools):
        raise ValueError(f"formal {baseline} lacks independent pool identities")
    seen = set()
    workers = set()
    for index, row in enumerate(segments):
        code = row["model"]
        returning = code in seen
        store = b1 and (closure or index > 0)
        action = ("start_store_new_worker" if store else
                  "wake_checkpoint_same_worker" if returning else "load_safetensors_cold")
        proof = row["formal_evidence"]
        if (row["step"] != index or row["gold"] not in {"exact", "semantic"}
                or row["action"] != action
                or proof["request_id"] != f"{run_id}-{index:02d}-{code}" or not proof["native_request_id"]
                or not proof["response_id"] or proof["decode_read_ranks"] != list(range(8))
                or proof["d_external_tokens"] != 560 or proof["d_local_cache_tokens"] != 0
                or proof["d_computed_tokens"] != 0 or not 0 < proof["rdma_bytes"] < float("inf")):
            raise ValueError(f"formal {baseline} lacks same-request remote KV and correct response at segment {index + 1}")
        if (proof["host_hit_tokens"] != (512 if returning else 0) or proof["host_direction"] != ("H2D" if returning else "D2H")
                or proof["host_copy_ranks"] != (list(range(8)) if returning else [0]) or proof["host_bytes"] <= 0
                or returning and proof["p_local_cache_tokens"] != 0 or index and proof["cross_model_zero_hit"] is not True):
            raise ValueError(f"formal {baseline} lacks the expected Host KV evidence at segment {index + 1}")
        if b1:
            timing = row["timing"]
            attribution = row["release_attribution"]
            if (timing["release_wait_s"] != 0 or timing["net_s"] != timing["total_s"]
                    or bool(attribution) != bool(index)):
                raise ValueError("formal B1 removed a wait without evidence that it was intentional")
            if attribution:
                human, necessary, unknown = (attribution[key] for key in (
                    "human_observation_s", "necessary_recovery_observed_s", "remaining_unattributed_s"))
                if (human != 0 or any(not isfinite(t) or t < 0 for t in (necessary, unknown))
                        or abs(necessary + unknown - timing["old_gpu_release_gate_s"]) > 1e-8):
                    raise ValueError("formal B1 release attribution does not cover the measured gate")
            cids, receipts = row["worker_containers"], row["store"]
            if set(cids) != {"P", "D"} or set(receipts) != set(cids):
                raise ValueError("formal B1 must record both new Worker identities")
            for role, cid in cids.items():
                if not re.fullmatch(r"[0-9a-f]{64}", cid) or cid in workers or cid in pools:
                    raise ValueError("formal B1 reused a container for a new Worker segment")
                workers.add(cid)
                receipt = receipts[role]
                if store:
                    from v7_b1_store_trace import check_trace_receipt

                    check_trace_receipt(receipt, code, cids[role], result["store_pool_container_ids"][role])
                elif receipt is not None:
                    raise ValueError("formal B1 initial SafeTensors segment reported an unexpected Store read")
        seen.add(code)
    if b1:
        return dict(segments=len(codes), first_loads=3, switches=len(codes) - 1, host_returns=len(codes) - 3,
                    remote_zero_compute=len(codes), store_loads=len(codes) if closure else len(codes) - 1)
    return dict(segments=7, first_loads=3, switches=6, host_returns=4, remote_zero_compute=7)


def read_b1_production_closure(entry, lock_path, lock_sha256, b2_manifest):
    path = Path(entry["path"])
    match = B1_PLAN_RE.fullmatch(path.parent.name)
    if not path.is_absolute() or path.name != "result.json" or match is None or match[1] != "CLOSURE":
        raise ValueError("formal B1 requires the canonical Store production closure result.json")
    root = path.parent.resolve(strict=True)
    closure = lock_record(root, dict(path="result.json", sha256=entry["sha256"]))
    if (closure["run_id"] != root.name or closure["protocol"] != "v7-b1-production-closure"
            or closure["passed"] is not True or closure["v7_config_lock_sha256"] != lock_sha256
            or closure["v7_b2_handoff"] != b2_handoff_identity(b2_manifest, lock_sha256)[0]
            or closure["formal_acceptance"] != verify_formal_b1_result(closure)):
        raise ValueError("formal B1 requires a complete Store closure on the same B2 lock")
    verify_b2_production_quality(root, closure)
    _, _, thresholds = b2_gsm8k_from_lock(lock_path, lock_sha256)
    if (closure["gsm8k_reference"]["minimum_correct"] != thresholds
            or fixed50_output_limits(closure["gsm8k_reference"]) != b2_gsm8k_limits_from_lock(lock_path, lock_sha256)):
        raise ValueError("Store production closure thresholds differ from the shared lock")
    return closure


def lock_record(root, entry, *, parse_json=True):
    relative = PurePosixPath(entry["path"])
    if relative.is_absolute() or ".." in relative.parts:
        raise ValueError("configuration evidence must be inside the lock bundle")
    path = root.joinpath(*relative.parts).resolve(strict=True)
    if not path.is_relative_to(root):
        raise ValueError("configuration evidence must be inside the lock bundle")
    data = path.read_bytes()
    if hashlib.sha256(data).hexdigest() != entry["sha256"]:
        raise ValueError(f"configuration evidence SHA-256 differs: {relative}")
    return json.loads(data) if parse_json else data


def glm_decode_budget_failure(root, proof):
    """Read a conservative native per-rank bound, including effective expert sharding."""
    if (proof["model"] != "G" or proof["kind"] != "resident_weight_lower_bound"
            or proof["parallel"] != dict(tp=1, dp=8, ep=False) or proof["gpu_memory_utilization"] != .72):
        raise ValueError("GLM arithmetic fallback requires the proposed TP1/DP8 EP-off geometry and .72 budget")
    replicated = proof["replicated_weight_bytes"]
    sharded = proof["rank_sharded_weight_bytes"]
    devices = proof["gpu_total_bytes"]
    sources = proof["sources"]
    if (set(sources) != {"replicated_layout", "sharded_layout", "devices"}
            or type(replicated) is not int or replicated <= 0
            or len(sharded) != 8 or any(type(size) is not int or size <= 0 for size in sharded)
            or len(devices) != 8 or any(type(size) is not int or size <= 0 for size in devices)):
        raise ValueError("GLM fallback requires rank-local weights, replicated placement and source pins")
    measured = {key: lock_record(root, source) for key, source in sources.items()}
    if (measured["replicated_layout"]["replicated_weight_bytes"] != replicated
            or measured["sharded_layout"]["rank_sharded_weight_bytes"] != sharded
            or [measured["devices"]["roles"]["D"]["reported_total_mib"] << 20] * 8 != devices):
        raise ValueError("GLM rank-residency arithmetic differs from the pinned inputs")
    if not any((replicated + weights) * 100 > total * 72 for weights, total in zip(sharded, devices, strict=True)):
        raise ValueError("GLM rank-local bound does not exceed the locked budget")


def pinned_source_cpu_rejection(proof, code, worker):
    """Verify the actual r24 CPU negative/positive pair without treating it as a GPU sample."""
    if (code not in R24_DP8_MODEL_PINS or proof["schema"] != "pd-v7-dp8-native-static-rejection-v1"
            or proof["kind"] != "pinned_source_cpu_rejection" or proof["role"] != "D"
            or proof["model"] != code or proof["runtime_root"] != R24_RUNTIME_ROOT
            or proof["image_id"] != worker["image_id"] or proof["vllm_version"] != "0.20.1"
            or proof["matrix"]["sha256"] != R24_DP8_MATRIX_SHA256
            or proof["parallel"] != dict(tp=1, dp=8) or proof["baseline_parallel"] != dict(tp=8, dp=1)
            or proof["pipeline_parallel_size"] != 1 or proof["qualified"] is not False
            or proof["candidate_ep_choices"] != ([True] if code == "K" else [False, True])
            or any(type(proof[key]) is not int or proof[key] != 0
                   for key in ("gpu_launches", "candidate_gpu_launches", "checkpoint_io_bytes"))
            or proof.get("run_id") is not None or proof.get("candidate_gpu_measurement") is not None):
        raise ValueError(f"{code} must use the fixed r24 Decode CPU rejection without a GPU run")
    sources = proof["sources"]
    pins = R24_DP8_NATIVE_PINS | R24_DP8_MODEL_PINS[code]
    if not pins.keys() <= sources.keys():
        raise ValueError("Decode DP8 CPU rejection is missing native source pins")
    for native, suffix in (("scheduler", "/nixl/scheduler.py"), ("engine_core", "/engine/core.py")):
        matches = [mount["source"] for mount in worker["mounts_ro"] if mount["target"].endswith(suffix)]
        if matches != [sources[native]["path"]]:
            raise ValueError(f"Decode DP8 CPU rejection does not bind the selected source: {code}/{native}")
    excerpts = {}
    for name, pin in pins.items():
        source = sources[name]
        if (source["sha256"] != pin or source["host"] != os.environ.get("SLLM_DECODE_HOST", "decode-node")
                or not PurePosixPath(source["path"]).is_absolute() or not source["excerpts"]):
            raise ValueError(f"Decode DP8 CPU rejection source pin differs: {code}/{name}")
        for excerpt in source["excerpts"]:
            text = excerpt["text"]
            if (not 0 < excerpt["start_line"] <= excerpt["end_line"]
                    or excerpt["end_line"] - excerpt["start_line"] + 1 != len(text.splitlines())
                    or hashlib.sha256(text.encode()).hexdigest() != excerpt["sha256"]):
                raise ValueError(f"Decode DP8 CPU rejection excerpt differs: {code}/{name}")
        excerpts[name] = "\n".join(excerpt["text"] for excerpt in source["excerpts"])

    tests = {
        "scheduler": ("set_xfer_handshake_metadata", "local_tp_ranks", [0], list(range(8)), "ValueError",
                      "NIXL publication requires exactly TP ranks 0 through 7"),
        "lifecycle": ("rank_rpc", "local_tp_ranks", [0], list(range(8)), "RuntimeError",
                      "pd_nixl_worker_rebind requires one receipt from each TP rank"),
        "worker": ("_pd_nixl_detach", "local_tp_world_size", 1, 8, "RuntimeError", "Unsupported NIXL worker geometry"),
    }
    for name, (function, field, dp8, tp8, error_type, error) in tests.items():
        record = proof["checks"][name]
        candidate, baseline = record["candidate"], record["baseline"]
        error_anchor = "{method} requires one receipt from each TP rank" if name == "lifecycle" else error
        if (record["function"] != function or error_anchor not in excerpts[name]
                or candidate[field] != dp8 or candidate["passed"] is not False
                or candidate["error_type"] != error_type or candidate["error"] != error
                or baseline[field] != tp8 or baseline["passed"] is not True):
            raise ValueError(f"Decode DP8 CPU rejection lacks the native negative and TP8 positive: {code}/{name}")
    scheduler = proof["checks"]["scheduler"]
    worker = proof["checks"]["worker"]["baseline"]
    if (proof["first_error"] != "ValueError: " + tests["scheduler"][-1] or scheduler["epoch"] != 0
            or scheduler["candidate"]["listener_started"] is not False or scheduler["baseline"]["listener_started"] is not True
            or scheduler["baseline"]["listener_kind"] != "CPU stub" or worker["scope"] != "geometry guard only"
            or worker["reached"] != "metadata"):
        raise ValueError(f"Decode DP8 CPU rejection first error differs: {code}")


def check_v4_decode_warmup_failure(root, evidence):
    result = lock_record(root, evidence["result"])
    plan = lock_record(root, evidence["plan"])
    native = lock_record(root, evidence["native"])
    run = result["run_id"]
    release = result["release"]
    before = plan["workers"]["D"]["engine"]
    # 保留失败时的实际角色和原始阶段，避免把 D 预热 OOM 当作 P 的原生容量拒绝。
    if (not FORMAL_B2_RE.fullmatch(run) or result["baseline"] != "B2" or result["passed"] is not False
            or release["run_id"] != run or release["passed"] is not True or release["common_zero_seconds"] < 60
            or plan["run_id"] != run or plan["role"] != "D"
            or plan["v7_config_lock_sha256"] != result["v7_config_lock_sha256"]
            or before["gpu_memory_utilization"] != .88 or before["max_num_batched_tokens"] != 16384
            or before.get("compilation_config", {}).get("max_cudagraph_capture_size") != 32
            or (native["run_id"], native["role"], native["model"]) != (run, "D", "D")
            or "CUDA_ERROR_OUT_OF_MEMORY" not in native["first_matching_error"]
            or "handle.hpp:154" not in native["first_matching_error"]
            or not any("deep_gemm_warmup.py" in line for line in native["native_excerpt"])):
        raise ValueError("V4 Decode 8K fallback lacks the original qualified-release DeepGEMM OOM")


def check_b2_feature(root, code, name, item, paired):
    """Validate the existing independent Phase A receipt for one selected setting."""
    status = item["status"]
    if status == "enabled_in_closure":
        if name not in {"batch", "kv_layout"} or "evidence" in item:
            raise ValueError(f"a standalone Phase A receipt is required for {code}/{name}")
        return
    if status not in {"verified", "fallback"} or status == "fallback" and name in {"jit", "kv_layout", "parsers"}:
        raise ValueError(f"unqualified Phase A feature: {code}/{name}")

    if status == "fallback":
        if not item["reason"].strip():
            raise ValueError(f"missing fallback reason: {code}/{name}")
        failure = lock_record(root, item["failure"])
        if name == "batch" and item["failure"].get("kind") == "v4_native_capacity":
            observed = lock_record(root, item["evidence"])
            tag = v4_split_budget_tag(observed["run_id"])
            if (code != "D" or v4_split_budget_tag(failure["run_id"]) != "KV84P88"
                    or failure["qualified"] is not False or failure["engine_max_model_len"] >= 32768
                    or failure["prior_batch_tokens"] != 16384 or failure["required_kv_gib"] <= failure["available_kv_gib"]
                    or tag not in {"KV84P88", "KV81P88", "KV81P85"} or observed["passed"] is not True
                    or observed["prompt_tokens"] < 32768 or observed["rank_count"] != 8
                    or failure["run_id"] == observed["run_id"] or set(item["plans"]) != {"P", "D"}):
                raise ValueError("V4 Prefill batch fallback lacks the native capacity rejection and qualified 32K run")
            decode_8k = tag == "KV81P85"
            if decode_8k:
                if not item.get("decode_warmup_failure"):
                    raise ValueError("V4 Decode 8K fallback requires the original DeepGEMM warmup failure")
                check_v4_decode_warmup_failure(root, item["decode_warmup_failure"])
            for role, limit in (("P", 8192), ("D", 8192 if decode_8k else 16384)):
                actual = lock_record(root, item["plans"][role])
                settings = actual["workers"][code]["engine"]
                selected = paired[role]["engine"]
                if (actual["role"] != role or actual["run_id"] != observed["run_id"]
                        or settings["max_num_batched_tokens"] != limit or selected["max_num_batched_tokens"] != limit
                        or settings["max_model_len"] != selected["max_model_len"]
                        or settings["gpu_memory_utilization"] != selected["gpu_memory_utilization"]
                        or selected["gpu_memory_utilization"] != dynamic_budget(tag, role)):
                    raise ValueError(f"{role} V4 batch fallback plan differs from the qualified probe")
            return
        if item["failure"].get("kind") == "physical_budget":
            if (code, name) != ("G", "parallel"):
                raise ValueError("rank-residency arithmetic applies only to GLM Decode DP8")
            glm_decode_budget_failure(root, failure)
            return
        if item["failure"].get("kind") == "pinned_source_cpu_rejection":
            if name != "parallel":
                raise ValueError("the native DP8 CPU rejection may only authorize a parallel fallback")
            pinned_source_cpu_rejection(failure, code, paired["D"])
            return
        if name == "context":
            cap = max(spec["engine"]["max_model_len"] for spec in paired.values())
            failed_run = failure["run_id"]
            if (not CONTEXT_RE.fullmatch(failed_run) or failed_run.split("-")[5] != code
                    or failure["qualified"] is not False or failure["requested_context"] <= cap
                    or failure["required_kv_gib"] <= failure["available_kv_gib"]):
                raise ValueError(f"context fallback lacks a native capacity rejection: {code}")
        else:
            failed_run = failure["run_id"]
            tag = {"parallel": "DP8", "eagle3": "EAGLE"}.get(name, name.upper())
            if (not failed_run.startswith(f"PD-V6-B2-V7A-{tag}-{code}-")
                    or failure["passed"] is not False or failure["failure_kind"] not in {
                        "oom", "arguments", "hybrid_nixl", "wake", "engine_incompatible"}
                    or not failure["first_error"].strip()):
                raise ValueError(f"invalid Phase A runtime fallback evidence: {code}/{name}")
            for source in failure["sources"].values():
                lock_record(root, source, parse_json=False)
            if not failure["sources"]:
                raise ValueError(f"fallback lacks the original runtime failure: {code}/{name}")
        if name not in {"context", "concurrency"}:
            return

    evidence = lock_record(root, item["evidence"])
    if name == "jit":
        roles = evidence["roles"]
        runs = evidence["run_ids"]
        valid = (evidence["passed"] is True and evidence["model"] == code and set(roles) == {"P", "D"}
                 and len(runs) == 2 and all(RUN_RE.fullmatch(run) and f"-JIT-{code}-C{i}-" in run
                                            for i, run in enumerate(runs, 1))
                 and all(row["cache_path"] and row["first_ready_bytes"] > 0 and row["verified_existing_access"]
                         for row in roles.values()))
    elif name == "graph":
        row = evidence["models"][code]
        valid = (GRAPH_RE.fullmatch(row["run_id"]) and f"-GRAPH-{code}-" in row["run_id"]
                 and row["image"] == paired["D"]["image_id"] and row["decode_capture_cap"] == 32
                 and row["common_zero_seconds"] >= 60 and len(row["segments"]) == 2
                 and [step["host_kv_tokens"] for step in row["segments"]] == [0, 512]
                 and all(step["gold"] in {"exact", "semantic"} and set(step["replays_by_rank"]) == set(map(str, range(8)))
                         and all(count > 0 for count in step["replays_by_rank"].values()) for step in row["segments"]))
    elif name == "prefix":
        hit = evidence["return_request"]
        run = evidence["run_id"]
        valid = (evidence["model"] == code and PREFIX_RE.fullmatch(run) and f"-PREFIX-{code}-" in run
                 and evidence["common_zero_seconds"] >= 60 and hit["passed"] is True
                 and hit["request_id"] == f"{run}-01-{code}" and hit["p_host_h2d_tokens"] == 512
                 and hit["p_local_cache_tokens"] == hit["d_local_cache_tokens"] == hit["d_computed_tokens"] == 0
                 and hit["rdma_bytes"] > 0)
    elif name == "context":
        run = evidence["run_id"]
        transfer = evidence["transfer"]
        context = CONTEXT_RE.fullmatch(run)
        valid = (evidence["model"] == code and context and f"-CONTEXT-{code}-" in run
                 and evidence["passed"] is True and evidence["dynamic_kv"] is True
                 and evidence["configured_max_model_len"] > 32768 and evidence["rank_count"] == 8
                 and evidence["gold"] in {"exact", "semantic"} and evidence["common_zero_seconds"] >= 60
                 and evidence["fixture_sha256"] == LONG_FIXTURE_SHA256[code] and evidence["prompt_tokens"] >= 32768
                 and transfer["external_tokens"] == evidence["prompt_tokens"] and transfer["computed_tokens"] == 0
                 and transfer["local_cache_tokens"] == 0 and transfer["rdma_bytes"] > 0
                 and context["dynamic_kv"] in model_dynamic_budget_tags(code)
                 and all(spec["engine"]["gpu_memory_utilization"] == dynamic_budget(context["dynamic_kv"], role)
                         and spec["engine"]["max_model_len"] == evidence["configured_max_model_len"]
                         for role, spec in paired.items()))
    elif name == "parsers":
        valid = (code == "K" and PARSERS_RE.fullmatch(evidence["run_id"]) and evidence["passed"] is True
                 and evidence["common_zero_seconds"] >= 60 and set(evidence["parsers"]) == {"reasoning", "tool_call"})
    elif name == "eagle3":
        result = lock_record(root, item["result"])
        run = result["run_id"]
        delta = evidence["native_counter_delta"]
        valid = (code == "K" and EAGLE_RE.fullmatch(run) and result["passed"] is True and result["closure_model"] == code
                 and result["release"]["run_id"] == run and result["release"]["passed"] is True
                 and result["release"]["common_zero_seconds"] >= 60 and evidence["passed"] is True
                 and evidence["request_id"] == f"{run}-01-eagle"
                 and evidence["response"]["usage"]["completion_tokens"] == 32
                 and 0 < delta["accepted_tokens"] <= delta["draft_tokens"] <= 4 * delta["drafts"])
    elif name == "concurrency":
        result = lock_record(root, item["result"])
        run = result["run_id"]
        actual = {role: lock_record(root, item["plans"][role]) for role in ("P", "D")}
        selected = {role: worker["engine"] for role, worker in paired.items()}
        caps = {role: e["max_num_seqs"] * e.get("data_parallel_size", 1) for role, e in selected.items()}
        peak = evidence["peak_running"]
        match = CONCURRENCY_RE.fullmatch(run)
        split_budget = v4_split_budget_tag(run) if code == "D" else None
        budget_tag = split_budget or (match["dynamic_kv"] if match else None)
        valid = ((split_budget or match and f"-CONCURRENCY-{code}-" in run)
                 and (budget_tag != "KV88" and not split_budget or code == "D" and all(
                     doc["workers"][code]["engine"]["max_model_len"] == selected[role]["max_model_len"]
                     and selected[role]["gpu_memory_utilization"] == dynamic_budget(budget_tag, role)
                     and (not split_budget or doc["workers"][code]["engine"]["max_num_batched_tokens"]
                          == selected[role]["max_num_batched_tokens"])
                     for role, doc in actual.items()))
                 and result["baseline"] == "B2" and result["closure_model"] == code and result["passed"] is True
                 and result["release"]["run_id"] == run and result["release"]["passed"] is True
                 and result["release"]["common_zero_seconds"] >= 60
                 and evidence["passed"] is True and evidence["configured_caps"] == caps
                 and evidence["requested"] == evidence["verified_response_shapes"] == caps["D"]
                 and set(peak) == {"P", "D"} and all(1 < peak[role] <= caps[role] for role in peak)
                 and evidence["observed_at_cap"] == {role: peak[role] == caps[role] for role in peak}
                 and all(doc["run_id"] == run and doc["role"] == role and doc["closure_model"] == code
                         and doc["workers"][code]["image_id"] == paired[role]["image_id"]
                         and doc["workers"][code]["engine"]["kv_transfer_config"]["engine_id"] == f"{run}-{role}-{code}"
                         and "kv_cache_memory_bytes" not in doc["workers"][code]["engine"]
                         and all(doc["workers"][code]["engine"].get(key, 1) == selected[role].get(key, 1)
                                 for key in ("max_num_seqs", "tensor_parallel_size", "data_parallel_size", "gpu_memory_utilization"))
                         for role, doc in actual.items()))
    else:
        # A runtime-capability receipt may have its own probe directory and pins.
        valid = (evidence["model"] == code and evidence["feature"] == name and evidence["passed"] is True
                 and evidence["common_zero_seconds"] >= 60 and bool(evidence["sources"]))
        for source in evidence["sources"].values():
            lock_record(root, source, parse_json=False)
    if not valid:
        raise ValueError(f"independent Phase A evidence does not verify {code}/{name}")


def cuda_graph_enabled(engine):
    compilation = engine.get("compilation_config") or {}
    return not engine["enforce_eager"] and compilation.get("cudagraph_mode") != "NONE"


def locked_worker_config(worker, role, code, features):
    from v7_prepare import CACHE_DIRS, DRAFT, ROLE_TOTAL

    engine = worker["engine"]
    environment = worker["environment"]
    tp, dp = engine["tensor_parallel_size"], engine.get("data_parallel_size", 1)
    expected_parallel = (8, 1) if role == "P" or features["parallel"]["status"] == "fallback" else (1, 8)
    ep = engine.get("enable_expert_parallel", False)
    caps = engine["max_num_seqs"] * dp
    if (engine["pipeline_parallel_size"] != 1 or (tp, dp) != expected_parallel
            or (role == "P" or code == "G" or dp == 1) and ep is not False
            or role == "D" and code == "K" and dp == 8 and ep is not True
            or not 32768 < engine["max_model_len"] <= CONTEXT_TARGET
            or caps <= 1 or caps > ROLE_TOTAL[role] or engine["max_num_seqs"] <= 1
            or not 0 < engine["max_num_batched_tokens"] <= 16384
            or engine["enable_prefix_caching"] is not (features["prefix"]["status"] != "fallback")
            or type(engine["enforce_eager"]) is not bool
            or (code != "K" or role != "D") and engine.get("speculative_config") is not None
            or "kv_cache_memory_bytes" in engine):
        raise ValueError(f"incomplete or inconsistent locked engine configuration: {role}/{code}")
    if (role == "D" and not engine["enforce_eager"]
            and engine["compilation_config"]["max_cudagraph_capture_size"] != 32):
        raise ValueError("Decode graph capture size must be 32")
    if code == "K":
        if (engine.get("enable_auto_tool_choice") is not True
                or any(engine.get(name) != "kimi_k2" for name in ("reasoning_parser", "tool_call_parser"))):
            raise ValueError("Kimi requires both native parsers")
        if role == "D":
            expected = dict(method="eagle3", model=DRAFT, num_speculative_tokens=4)
            if engine.get("speculative_config") != (None if features["eagle3"]["status"] == "fallback" else expected):
                raise ValueError("Kimi EAGLE3 must match the qualified setting")
    cache, = worker["mounts_rw"]
    source = PurePosixPath(cache["source"])
    label, volume = {"P": ("PREFILL", 2), "D": ("DECODE", 1)}[role]
    archive_root = f"/archive/volume{volume}/pd-1p1d-baselines/persistent-jit-cache"
    expected_cache = PurePosixPath(os.environ.get(f"SLLM_{label}_JIT_ROOT", archive_root)) / code
    if (cache["target"] != CACHE_MOUNT or source.parent != expected_cache
            or not re.fullmatch(r"[a-f0-9]{20}", source.name)
            or any(environment.get(key) != f"{CACHE_MOUNT}/{subdir}" for key, subdir in CACHE_DIRS.items())
            or environment.get("UCX_IB_GID_INDEX") != "3" or environment.get("UCX_IB_ROCE_REACHABILITY_MODE") != "route"
            or code == "D" and environment.get("TILELANG_CACHE_DIR") != f"{CACHE_MOUNT}/tilelang"
            or code == "G" and (environment.get("NCCL_ALGO") != "allreduce:tree"
                                or environment.get("NCCL_IB_DISABLE") != "1"
                                or role == "P" and environment.get("GLM53_SLEEP_FD_SOCKET") != "/joint-ipc/kv.sock")):
        raise ValueError(f"locked cache or model environment differs: {role}/{code}")
    return dict(graph=cuda_graph_enabled(engine), context=engine["max_model_len"] == CONTEXT_TARGET,
                batch=engine["max_num_batched_tokens"] == 16384, concurrency=caps == ROLE_TOTAL[role])


def bind_b2_config(plan, lock_path, lock_sha256):
    """Bind pinned plans with standalone Phase A evidence, pending the combined B2 closure."""
    role, run = plan["role"], plan["run_id"]
    sequence = locked_b2_sequence(run)
    if (sequence is None or sequence != plan["sequence"] or plan["protocol"] != "v6"
            or role not in {"P", "D"} or plan["baseline"] != "B2" or plan["closure_model"] is not None
            or plan["weight_store_gib"] != 0 or plan["host_kv_gib"] != (813 if role == "P" else 0)
            or plan["end_release_s"] != 60 or set(plan["workers"]) != set("KGD")):
        raise ValueError("expected a fresh formal B2 sequence and the frozen 813 GiB pool geometry")
    codes = B2_SEQUENCES[sequence]
    seen = set()
    for index, (step, code) in enumerate(zip(plan["steps"], codes, strict=True)):
        expected = dict(step=index, model=code, old_model=codes[index - 1] if index else None,
                        action="wake_checkpoint_same_worker" if code in seen else "load_safetensors_cold",
                        measurement="switch" if index else "first_cold_start")
        if step != expected:
            raise ValueError("formal B2 sequence steps differ from the frozen plan")
        seen.add(code)
    return bind_v7_common_workers(plan, lock_path, lock_sha256)


def bind_v7_common_workers(plan, lock_path, lock_sha256):
    role, run = plan["role"], plan["run_id"]
    if lock_path is None:
        source = Path(__file__).with_name("s1-workers.json")
        selected = json.loads(source.read_bytes())[role]
        if (B1_PLAN_RE.fullmatch(run) or FORMAL_B2_RE.fullmatch(run))[1] != plan["sequence"] or set(selected) != set(plan["workers"]):
            raise ValueError("direct S1 worker inputs differ from the planned sequence")
        for code, spec in selected.items():
            native = plan["workers"][code]
            if spec["blockers"] or native["blockers"] or any(spec[key] != native[key] for key in (
                    "role", "model", "image_id", "python", "checkpoint", "checkpoint_identity", "checkpoint_revision", "docker")):
                raise ValueError(f"direct S1 worker identity differs: {role}/{code}")
            if any(spec["engine"].get(key) != native["engine"].get(key) for key in (
                    "host", "port", "model", "served_model_name", "load_format", "enable_sleep_mode")):
                raise ValueError(f"direct S1 worker endpoint or loader differs: {role}/{code}")
            spec["engine"]["kv_transfer_config"]["engine_id"] = f"{run}-{role}-{code}"
        return plan | {"workers": selected, "qualification": f"direct-{plan['sequence'].lower()}", "v7_config_lock_sha256": None,
                       "worker_inputs_sha256": digest(source), "v7_b2_closure_checks": {}}
    lock_path = lock_path.resolve(strict=True)
    root = lock_path.parent
    data = lock_path.read_bytes()
    if hashlib.sha256(data).hexdigest() != lock_sha256:
        raise ValueError("formal B2 configuration lock SHA-256 differs")
    lock = json.loads(data)
    graph_policy = lock.get("prefill_cudagraph_mode")
    if (lock["protocol"] != "v7-b2-config-lock" or lock["status"] != B2_CANDIDATE
            or lock["agents_sha256"] != B2_AGENTS_SHA256 or lock["matrix_sha256"] != plan["matrix_sha256"]
            or graph_policy not in (None, "NONE") or set(lock["models"]) != set("KGD")):
        raise ValueError("configuration lock policy, candidate state, matrix or model set differs")
    resolve_b2_gsm8k(root, lock["gsm8k"])
    workers, checks = {}, {}
    for code, row in lock["models"].items():
        refs = row["plans"]
        if set(refs) != {"P", "D"} or set(row["runtime"]) != set(refs):
            raise ValueError("configuration lock must bind both roles")
        features = row["features"]
        required = {"jit", "prefix", "kv_layout", "graph", "parallel", "context", "batch", "concurrency"}
        if code == "K":
            required.update(("parsers", "eagle3"))
        if set(features) != required:
            raise ValueError(f"missing required Phase A feature qualification for {code}")

        candidate_id = f"v7-b2-candidate-{code}"
        paired, settings = {}, {}
        for which, ref in refs.items():
            original = lock_record(root, ref)
            spec = original["workers"][code]
            runtime = row["runtime"][which]
            if (original["protocol"] != "v6" or original["status"] != B2_CANDIDATE or original["run_id"] != candidate_id
                    or original["matrix_sha256"] != plan["matrix_sha256"] or original["role"] != which
                    or original["baseline"] != "B2" or original["closure_model"] != code
                    or set(original["workers"]) != {code} or original["weight_store_gib"] != 0
                    or original["host_kv_gib"] != (813 if which == "P" else 0)
                    or spec["role"] != which or spec["model"] != code or spec["blockers"]
                    or spec["engine"]["kv_transfer_config"]["engine_id"] != f"{candidate_id}-{which}-{code}"
                    or any(not runtime.get(field) for field in ("vllm", "lmcache", "nixl", "ucx"))
                    or not isinstance(runtime["kv_layout"], dict) or not runtime["kv_layout"]):
                raise ValueError(f"candidate plan provenance differs: {which}/{code}")
            if runtime["vllm"] != ("0.30.0" if code == "G" else "0.20.1"):
                raise ValueError(f"unexpected candidate vLLM version: {which}/{code}")
            lock_record(root, runtime["overlay"], parse_json=False)
            settings[which] = locked_worker_config(spec, which, code, features)
            paired[which] = spec

        for name, item in features.items():
            check_b2_feature(root, code, name, item, paired)
        checks[code] = sorted(name for name, item in features.items() if item["status"] == "enabled_in_closure")
        if graph_policy == "NONE":
            prefill = paired["P"]["engine"].get("compilation_config") or {}
            if prefill.get("cudagraph_mode") != "NONE" or not settings["D"]["graph"]:
                raise ValueError(f"CUDA Graph policy requires Prefill NONE and Decode Graph enabled: {code}")
        for name in settings["P"]:
            enabled = settings["D"][name] if name == "graph" and graph_policy == "NONE" else all(
                item[name] for item in settings.values())
            if (features[name]["status"] != "fallback") != enabled:
                raise ValueError(f"locked {name} does not match the candidate settings: {code}")
        ratios = tuple(paired[role]["engine"]["gpu_memory_utilization"] for role in ("P", "D"))
        if code != "D" and ratios != (.72, .72):
            raise ValueError(f"unexpected paired GPU budget: {code}")
        if code == "D":
            if ratios not in {(.88, .88), (.90, .90), *V4_SPLIT_BUDGETS.values()}:
                raise ValueError("V4 requires a qualified P/D dynamic budget")
            audit = lock_record(root, row["gpu_budget_audit"])
            if (audit["ratio"] != .72 or audit["model"] != "DeepSeek-V4-Pro"
                    or audit["geometry"] != "TP8/DP1" or audit["source"]["weight_included_in_non_kv_profile"] is not True
                    or set(audit["roles"]) != {"P", "D"} or any(
                        round(item["ratio_bound_gib"], 3) != 101.089 or item["logged_weight_gib"] != 102.42
                        for item in audit["roles"].values())):
                raise ValueError("V4 GPU budget exception lacks the paired weight-over-budget audit")

        source = paired[role]
        inherited = plan["workers"][code]
        for key in ("image_id", "python", "checkpoint_identity", "checkpoint_revision"):
            if any(spec[key] != inherited[key] for spec in paired.values()):
                raise ValueError(f"paired plan differs from the frozen worker identity: {code}/{key}")
        for key in ("role", "model", "docker", "checkpoint"):
            if source[key] != inherited[key]:
                raise ValueError(f"locked plan differs from the frozen worker {role}/{code}/{key}")
        for key in ("host", "port", "model", "served_model_name", "load_format", "enable_sleep_mode"):
            if source["engine"].get(key) != inherited["engine"].get(key):
                raise ValueError(f"locked worker endpoint or loader differs: {role}/{code}/{key}")
        spec = deepcopy(source)
        connector = spec["engine"]["kv_transfer_config"]
        connector["engine_id"] = inherited["engine"]["kv_transfer_config"]["engine_id"]
        if connector["engine_id"] != f"{run}-{role}-{code}" or inherited["blockers"]:
            raise ValueError(f"inherited formal worker identity or prerequisites differ: {role}/{code}")
        workers[code] = spec
    return plan | {"workers": workers, "v7_config_lock_sha256": lock_sha256, "v7_b2_closure_checks": checks}


def b2_handoff_identity(manifest_path, lock_sha256):
    raw = manifest_path.read_bytes()
    index = json.loads(raw)
    scope = index.get("scope")
    expected_sequences = ("S1",) if scope == "s1-first" else tuple(B2_SEQUENCES)
    if (index["protocol"] != "v7-b2-handoff-to-b1" or index["v7_config_lock_sha256"] != lock_sha256
            or scope not in (None, "s1-first") or set(index["sequences"]) != set(expected_sequences)):
        raise ValueError("B1 requires B2 closure and S1/S2/S3 on the same lock")
    refs = {"closure": index["closure"], **{label: index["sequences"][label] for label in expected_sequences}}
    runs = {}
    for label, entry in refs.items():
        path = Path(entry["path"])
        run = path.parent.name
        expected = "CLOSURE" if label == "closure" else label
        if (not path.is_absolute() or path.name != "result.json" or not re.fullmatch(r"[a-f0-9]{64}", entry["sha256"])
                or not re.fullmatch(rf"PD-V6-B2-V7B-{expected}-\d{{8}}T\d{{6}}Z", run)):
            raise ValueError(f"B1 requires the canonical B2 {label} result pin")
        runs[label] = run
    stamps = [run.rsplit("-", 1)[-1] for run in runs.values()]
    if stamps != sorted(set(stamps)):
        raise ValueError("B1 requires B2 closure/S1/S2/S3 in chronological order")
    identity = dict(manifest_sha256=hashlib.sha256(raw).hexdigest(), closure_sha256=refs["closure"]["sha256"], runs=runs)
    if scope is not None:
        identity["scope"] = scope
    return identity, index


def verify_b2_for_b1(manifest_path, lock_path, lock_sha256, matrix_sha256):
    """Require the native closure and all three complete, independent B2 sequence archives."""
    identity, index = b2_handoff_identity(manifest_path, lock_sha256)
    closure_ref = index["closure"]
    closure = read_b2_production_closure(closure_ref, lock_path, lock_sha256)
    archives = [(Path(closure_ref["path"]).parent.resolve(strict=True), closure)]
    for sequence in index["sequences"]:
        ref = index["sequences"][sequence]
        path = Path(ref["path"])
        match = FORMAL_B2_RE.fullmatch(path.parent.name)
        if not path.is_absolute() or path.name != "result.json" or match is None or match[1] != sequence:
            raise ValueError(f"B1 requires the original B2 {sequence} result.json")
        root = path.parent.resolve(strict=True)
        result = lock_record(root, dict(path="result.json", sha256=ref["sha256"]))
        if (result["protocol"] != "v7-b2" or result["run_id"] != root.name or result["sequence"] != sequence
                or result["v7_config_lock_sha256"] != lock_sha256
                or result["production_closure_sha256"] != closure_ref["sha256"] or result["passed"] is not True
                or result["formal_acceptance"] != verify_formal_b2_result(result)):
            raise ValueError(f"B1 requires a qualified B2 {sequence} on the same production closure and lock")
        archives.append((root, result))
    if len({result["host_kv_pool_container_id"] for _, result in archives}) != len(archives):
        raise ValueError("B1 requires chronological B2 closure and independent Host KV pools")
    for root, result in archives:
        run_id = result["run_id"]
        if (result["baseline"] != "B2" or read(root / "release-both.json") != result["release"]
                or read(root / "memory-both.json") != result["memory"]):
            raise ValueError(f"B2 archived release or memory differs from the verdict: {run_id}")
        for role in ("P", "D"):
            plan = read(root / f"plan-{role}.json")
            if (plan["run_id"] != run_id or plan["role"] != role or plan["baseline"] != "B2"
                    or plan["sequence"] != result["sequence"] or plan["matrix_sha256"] != matrix_sha256
                    or plan["v7_config_lock_sha256"] != lock_sha256
                    or digest(root / f"release-{role}.txt") != result["release"]["nodes"][role]["trace_sha256"]):
                raise ValueError(f"B2 archived {role} plan or release trace differs: {run_id}")
        for row in result["segments"]:
            event = root / f"{row['step']:02d}-{row['model']}" / "segment-result.json"
            if read(event) != row:
                raise ValueError(f"B2 archived segment differs: {run_id}/{row['step']}")
    return identity


def require_v7_b1_store_paths(paths):
    if set(paths) != set("KGD") or any(set(roles) != {"P", "D"} for roles in paths.values()):
        raise ValueError("B1 requires the two frozen Store paths for all three models")
    for code, roles in paths.items():
        decode = PurePosixPath(roles["D"])
        default_roots = ":".join(f"/archive/volume{volume}/pd-1p1d-baselines" for volume in (2, 3))
        roots = (PurePosixPath(root) for root in os.environ.get("SLLM_DECODE_STORE_ROOTS", default_roots).split(":"))
        if not any(decode.is_relative_to(root) for root in roots) or ".." in decode.parts:
            raise ValueError(f"frozen {code} Decode Store is outside the v7 brick2/brick3 roots: {decode}")


def bind_b1_store_worker(native, locked, store):
    """Apply common settings to the original Store worker without replacing its loader or artifacts."""
    from v7_prepare import CACHE_DIRS

    code, role = native["model"], native["role"]
    candidate = locked["engine"]
    geometry = (candidate["tensor_parallel_size"], candidate.get("data_parallel_size", 1),
                candidate["pipeline_parallel_size"], candidate.get("enable_expert_parallel", False))
    if geometry != (8, 1, 1, False):
        raise ValueError(f"frozen Store requires TP8/DP1/PP1 EP-off; common lock differs: {role}/{code} {geometry}")
    old_engine, store_engine = native["engine"], store["engine"]
    common_engine = {"gpu_memory_utilization", "kv_cache_memory_bytes", "enforce_eager", "compilation_config",
                     "enable_prefix_caching", "max_model_len", "max_num_batched_tokens", "max_num_seqs",
                     "data_parallel_size", "enable_expert_parallel", "reasoning_parser", "tool_call_parser",
                     "enable_auto_tool_choice", "speculative_config"}
    drift = {key for key in old_engine.keys() | candidate.keys() if old_engine.get(key) != candidate.get(key)}
    if (drift - common_engine or any(old_engine.get(key) != store_engine.get(key)
                                     for key in store_engine.keys() | old_engine.keys()
                                     if key not in {"load_format", "model_loader_extra_config"})):
        raise ValueError(f"common lock conflicts with the frozen Store engine: {role}/{code} {sorted(drift - common_engine)}")
    common_env = set(CACHE_DIRS) | {"TILELANG_CACHE_DIR", "PD_KIMI_V7_FOUR_RAILS", "PD_V7_GRAPH_TRACE"}
    old_env, locked_env = native["environment"], locked["environment"]
    drift = {key for key in old_env.keys() | locked_env.keys() if old_env.get(key) != locked_env.get(key)}
    if drift - common_env or any(key in common_env and store["environment"].get(key) != old_env.get(key) for key in drift):
        raise ValueError(f"common lock conflicts with the frozen Store environment: {role}/{code} {sorted(drift - common_env)}")
    mounts = [{item["target"]: item for item in worker["mounts_ro"]} for worker in (native, locked, store)]
    old_mounts, shared_mounts, store_mounts = mounts
    protected = {target for target, item in store_mounts.items() if old_mounts.get(target) != item}
    if (any(old_mounts.get(target) != shared_mounts.get(target) for target in protected)
            or set(old_mounts) - set(shared_mounts) or any(len(table) != len(worker["mounts_ro"])
                                                         for table, worker in zip(mounts, (native, locked, store), strict=True))):
        raise ValueError(f"common lock would replace a frozen Store mount: {role}/{code}")
    worker = deepcopy(store)
    for table, selected, keys in ((worker["engine"], candidate, common_engine),
                                  (worker["environment"], locked_env, common_env)):
        for key in keys:
            if key in selected:
                table[key] = deepcopy(selected[key])
            else:
                table.pop(key, None)
    worker["mounts_ro"] = deepcopy(list((shared_mounts | {target: mount for target, mount in store_mounts.items()
                                                        if target in protected}).values()))
    for key in ("mounts_rw", "cold_timing_sha256"):
        worker[key] = deepcopy(locked[key])
    return worker


def bind_b1_config(plan, lock_path, lock_sha256, b2_manifest):
    """Render Phase C only from the same lock and the complete Phase B handoff."""
    match = B1_PLAN_RE.fullmatch(plan["run_id"] or "")
    if (match is None or plan["sequence"] != ("S1" if match[1] == "CLOSURE" else match[1])
            or plan["baseline"] != "B1" or plan["protocol"] != "v6" or plan["closure_model"] is not None
            or plan["role"] not in {"P", "D"} or plan["weight_store_gib"] != 864 or plan["end_release_s"] != 60
            or plan["host_kv_gib"] != (813 if plan["role"] == "P" else 0)
            or set(plan["workers"]) != set("KGD") or set(plan["store_workers"]) != set("KGD")):
        raise ValueError("expected a Phase C B1 CPU plan with the frozen Store and Host KV resources")
    role = plan["role"]
    # 原始 B2 跨机归档在 P 上验完整证据，D 只读同一份共享索引及配置锁。
    evidence = {}
    if lock_path is not None:
        evidence = (verify_b2_for_b1(b2_manifest, lock_path, lock_sha256, plan["matrix_sha256"])
                    if role == "P" else b2_handoff_identity(b2_manifest, lock_sha256)[0])
    if evidence.get("scope") == "s1-first" and match[1] not in {"CLOSURE", "S1"}:
        raise ValueError("the S1 handoff only authorizes the B1 closure and S1")
    require_v7_b1_store_paths(plan["v7_b1_store_paths"])
    sidecar = plan["store_sidecar"]
    codes = B1_CLOSURE_MODELS if match[1] == "CLOSURE" else B2_SEQUENCES[plan["sequence"]]
    actions = ["start_store_new_worker"] * len(codes)
    if match[1] != "CLOSURE":
        actions[0] = "load_safetensors_cold"
    if (sidecar["role"] != role or sidecar["blockers"] or set(sidecar["artifacts"]) != set("KGD")
            or [row["model"] for row in plan["steps"]] != list(codes)
            or [row["action"] for row in plan["steps"]] != actions):
        raise ValueError("B1 Store sidecar or worker lifecycle differs from the frozen plan")
    bound = bind_v7_common_workers(plan, lock_path, lock_sha256)
    for code, store in plan["store_workers"].items():
        artifact = store["store_artifact"]
        expected = sidecar["artifacts"][code]
        if (store["blockers"] or store["role"] != role or store["model"] != code
                or any(store[key] != plan["workers"][code][key] for key in (
                    "image_id", "python", "checkpoint", "checkpoint_identity", "checkpoint_revision"))
                or artifact["path"] != plan["v7_b1_store_paths"][code][role]
                or expected != dict(source=artifact["path"], container_path=artifact["logical"])
                or dict(source=artifact["path"], target=artifact["logical"]) not in store["mounts_ro"]
                or dict(source=artifact["path"], target=artifact["logical"]) not in sidecar["mounts_ro"]
                or artifact["load_format"] != store["engine"]["load_format"] or not store["deadline_env"]):
            raise ValueError(f"B1 would use a different or missing frozen Store artifact: {role}/{code}")
    return bound | {"store_workers": {code: bind_b1_store_worker(plan["workers"][code], bound["workers"][code], store)
                                     for code, store in plan["store_workers"].items()},
                    "v7_b2_handoff": evidence}


def prepare_production_candidate(graph, context, source_pin, *, eagle3=False):
    """Carry the measured graph worker into the candidate lock without another launch."""
    model, role = graph["closure_model"], graph["role"]
    run = graph["run_id"]
    worker = graph["workers"][model]
    if (not re.fullmatch(r"[0-9a-f]{64}", source_pin)
            or graph["baseline"] != "B2" or role not in {"P", "D"} or model not in {"K", "G", "D"}
            or not GRAPH_RE.fullmatch(run) or run.split("-")[5] != model
            or graph["v7_probe"]["kind"] != "v7-stage-a-native-graph"
            or worker["engine"]["enforce_eager"] is not False
            or (role == "D" and worker["engine"]["compilation_config"]["max_cudagraph_capture_size"] != 32)
            or (eagle3 and (model, role) != ("K", "D"))):
        raise ValueError("expected an archived native Graph worker for the selected model and role")
    match = CONTEXT_RE.fullmatch(context["run_id"])
    if (not match or match["dynamic_kv"] not in model_dynamic_budget_tags(model) or context["run_id"].split("-")[5] != model
            or context["model"] != model
            or context["passed"] is not True or context["dynamic_kv"] is not True
            or context["prompt_tokens"] < 32768 or context["rank_count"] != 8
            or context["common_zero_seconds"] < 60):
        raise ValueError("a qualified standalone 32K context receipt is required")
    pin = hashlib.sha256(f'{source_pin}:{graph["v7_probe"]["overlay_fingerprint"]}'.encode()).hexdigest()
    changes = ["memory", "batched-tokens", "context", "concurrency", "prefix-cache"]
    if model == "K":
        changes.append("parsers")
    if eagle3:
        changes.append("eagle3")
    selected = candidate(graph, model, changes, pin, context_len=context["configured_max_model_len"],
                         gpu_memory_utilization=DYNAMIC_KV_RATIOS[match["dynamic_kv"]])["worker"]
    candidate_id = f"v7-b2-candidate-{model}"
    selected["engine"]["kv_transfer_config"]["engine_id"] = f"{candidate_id}-{role}-{model}"
    # 继承实机 Graph 的挂载。组合验收由同 SHA 的 B2 生产闭环完成。
    selected["blockers"] = worker["blockers"].copy()
    plan = {key: value for key, value in graph.items() if key != "v7_probe"}
    return plan | {"status": B2_CANDIDATE, "run_id": candidate_id, "workers": {model: selected}}


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("plan", type=Path)
    cli.add_argument("output", type=Path)
    cli.add_argument("--source-manifest", type=Path, required=True)
    cli.add_argument("--provision-cache", action="store_true", help="create only the bound cache leaf on its real role host")
    cli.add_argument("--qualified-context", type=Path, help="render a pending production candidate from an archived Graph plan")
    cli.add_argument("--eagle3", action="store_true", help="include independently qualified EAGLE3 on Kimi Decode")
    args = cli.parse_args()
    plan = json.loads(args.plan.read_bytes())
    source = digest(args.source_manifest)
    if args.qualified_context:
        if args.provision_cache:
            cli.error("provision a production candidate only after the complete lock passes")
        bound = prepare_production_candidate(plan, read(args.qualified_context), source, eagle3=args.eagle3)
    else:
        if args.eagle3:
            cli.error("EAGLE3 requires --qualified-context")
        bound = bind_cache_probe(plan, Path(__file__).resolve().parent, source)
    if args.provision_cache:
        probe = bound["v7_probe"]
        provision(bound["role"], probe["cache_mount"], probe["model"], allow_create=True)
    with args.output.open("x", encoding="utf-8") as target:
        json.dump(bound, target, indent=2)
        target.write("\n")


if __name__ == "__main__":
    main()

