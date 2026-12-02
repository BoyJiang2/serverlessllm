"""Prepare local-only v7 plans from frozen or freshly rendered v6 worker plans."""
import argparse
from copy import deepcopy
import hashlib
import json
import os
from pathlib import Path, PurePosixPath

CACHE_DIRS = {
    "CUDA_CACHE_PATH": "cuda",
    "TRITON_CACHE_DIR": "triton",
    "TORCHINDUCTOR_CACHE_DIR": "inductor",
    "VLLM_CACHE_ROOT": "vllm",
    "FLASHINFER_WORKSPACE_BASE": "flashinfer",
    "XDG_CACHE_HOME": "xdg",
}
ROLE_TOTAL = {"P": 256, "D": 512}
CONTEXT_TARGET = 262144
DRAFT = "/mnt/raid/models/Kimi-K26-eagle3"
FEATURES = ("memory", "batched-tokens", "context", "concurrency", "graph", "prefix-cache", "dp8", "ep", "parsers", "eagle3")
CACHE_MOUNT = "/pd-jit"
RAILS = [f"mlx5_{rank // 2 + 1}:1" for rank in range(8)]


def read(path):
    return json.loads(path.read_bytes())


def fingerprint(value):
    encoded = json.dumps(value, ensure_ascii=True, sort_keys=True, separators=(",", ":")).encode()
    return hashlib.sha256(encoded).hexdigest()


def candidate(plan, model, changes, overlay_sha, *, store=False, context_len=CONTEXT_TARGET,
              gpu_memory_utilization=.72):
    role, baseline = plan["role"], plan["baseline"]
    if plan["protocol"] != "v6" or baseline not in {"B1", "B2"} or role not in ROLE_TOTAL:
        raise ValueError("expected one of the pinned v6 P/D plans")
    if store and baseline != "B1":
        raise ValueError("Store is used only by B1")
    if len(set(changes)) != len(changes) or set(changes).difference(FEATURES):
        raise ValueError("duplicate or unknown configuration change")
    v4_budgets = {.81, .84, .86, .88, .90} if role == "P" else {.85, .88, .90}
    if gpu_memory_utilization != .72 and (model != "D" or "memory" not in changes
                                          or gpu_memory_utilization not in v4_budgets):
        raise ValueError("only V4 may use an approved role-specific dynamic GPU budget")
    if (type(context_len) is not int or not 32768 < context_len <= CONTEXT_TARGET
            or (context_len != CONTEXT_TARGET and "context" not in changes)):
        raise ValueError("explicit context length requires a context change and room above 32768")
    old = plan["store_workers" if store else "workers"][model]
    worker = deepcopy(old)
    engine, env = worker["engine"], worker["environment"]
    if worker["role"] != role or worker["model"] != model or worker["blockers"]:
        raise ValueError("worker plan has blockers or incorrect identity")
    if engine["pipeline_parallel_size"] != 1 or engine["tensor_parallel_size"] != 8:
        raise ValueError("source must be the pinned TP8/DP1 worker")
    if env["UCX_IB_GID_INDEX"] != "3" or env["UCX_IB_ROCE_REACHABILITY_MODE"] != "route":
        raise ValueError("RoCE route/GID configuration drift")
    if model == "G" and (env.get("NCCL_IB_DISABLE") != "1" or env.get("PD_GLM53_UCX_FOUR_RAILS") != "1"):
        raise ValueError("GLM transport overlay drift")
    if role == "P" and model == "G" and env.get("GLM53_SLEEP_FD_SOCKET") != "/joint-ipc/kv.sock":
        raise ValueError("GLM vLLM Sleep FD socket drift")

    engine.setdefault("data_parallel_size", 1)
    engine.setdefault("enable_expert_parallel", False)
    blockers = []
    for change in changes:
        if change == "memory":
            engine["gpu_memory_utilization"] = gpu_memory_utilization
            engine.pop("kv_cache_memory_bytes")
        elif change == "batched-tokens":
            engine["max_num_batched_tokens"] = 16384
        elif change == "context":
            engine["max_model_len"] = context_len
        elif change == "concurrency":
            engine["max_num_seqs"] = ROLE_TOTAL[role] // engine["data_parallel_size"]
        elif change == "graph":
            engine["enforce_eager"] = False
            if role == "D":
                engine["compilation_config"] = engine.get("compilation_config", {}) | {"max_cudagraph_capture_size": 32}
        elif change == "prefix-cache":
            engine["enable_prefix_caching"] = True
        elif change == "dp8":
            if role != "D":
                raise ValueError("v7 DP8 candidate applies to Decode only")
            engine.update(tensor_parallel_size=1, data_parallel_size=8)
            if "concurrency" in changes:
                # 保持角色总并发不变，并发配额按每个 DP rank 分摊。
                engine["max_num_seqs"] = ROLE_TOTAL[role] // 8
            blockers.append("DP8 needs lifecycle coverage for all engine cores, distinct transport identity and local rank rail validation")
        elif change == "ep":
            if role != "D" or model not in {"K", "D"} or engine["data_parallel_size"] != 8:
                raise ValueError("EP candidate requires Kimi or V4 Decode DP8")
            engine["enable_expert_parallel"] = True
        elif change == "parsers":
            if model != "K":
                raise ValueError("kimi_k2 parsers are Kimi-only")
            engine.update(reasoning_parser="kimi_k2", tool_call_parser="kimi_k2", enable_auto_tool_choice=True)
        elif change == "eagle3":
            if model != "K" or role != "D":
                raise ValueError("first EAGLE3 probe is on Kimi Decode")
            engine["speculative_config"] = dict(method="eagle3", model=DRAFT, num_speculative_tokens=4)
            worker["mounts_ro"].append(dict(source=DRAFT, target=DRAFT))
            blockers.append("Verify pinned checkpoint and whether the native draft algorithm realizes steps=3, topk=1")
    if model == "K":
        env["PD_KIMI_V7_FOUR_RAILS"] = "1"
        blockers.append(f"Mount and qualify the Kimi {role} NIXL overlay for the selected topology")

    # Run ID, port and storage loader do not describe a compiled kernel. The
    # verified overlay manifest still splits incompatible source revisions.
    compiled = {
        name: value for name, value in engine.items()
        if name not in {"host", "port", "kv_transfer_config", "served_model_name",
                        "load_format", "model_loader_extra_config", "enable_sleep_mode"}
    }
    compiled["connector_class"] = engine["kv_transfer_config"]["kv_connector"]
    signature = fingerprint(dict(image=worker["image_id"], checkpoint=worker["checkpoint_identity"],
                                 revision=worker.get("checkpoint_revision"), overlay=overlay_sha, engine=compiled))
    label, volume = {"P": ("PREFILL", 2), "D": ("DECODE", 1)}[role]
    archive_root = f"/archive/volume{volume}/pd-1p1d-baselines/persistent-jit-cache"
    root = PurePosixPath(os.environ.get(f"SLLM_{label}_JIT_ROOT", archive_root)) / model / signature[:20]
    worker["mounts_rw"] = [dict(source=str(root), target=CACHE_MOUNT)]
    env.update({key: f"{CACHE_MOUNT}/{subdir}" for key, subdir in CACHE_DIRS.items()})
    if model == "D":
        # TileLang 默认读取 $HOME/.tilelang，与其余缓存工具使用的 XDG 无关。
        env["TILELANG_CACHE_DIR"] = f"{CACHE_MOUNT}/tilelang"
    # Keep the source plan and connector binding immutable. This local record
    # is deliberately rejected by the ordinary v6 worker command.
    inherited_id = engine["kv_transfer_config"].pop("engine_id")
    worker["blockers"].append("v7 CPU candidate only; render a new bound plan after handoff")
    native_flags = {k: v for k, v in engine.items() if k not in {"host", "port", "kv_transfer_config"}}
    return dict(protocol="v7-phase-a-draft", status="CPU_PREPARED", role=role, model=model, baseline=baseline,
                load="store" if store else "safetensors", changes=list(changes), source_engine_id=inherited_id,
                overlay_sha256=overlay_sha, architecture="H20", cache_key_sha256=signature,
                transport=dict(rail_by_role_local_rank=RAILS, single_rail_per_rank=True),
                requested_role_concurrency=ROLE_TOTAL[role],
                proposed_role_concurrency=engine["max_num_seqs"]*engine["data_parallel_size"],
                configured_spec=dict(steps=3, topk=1, draft=4) if "eagle3" in changes else None,
                pending=blockers, engine_options=native_flags, worker=worker)


def cache_snapshot(root):
    # Record metadata only. Do not re-read JIT payloads or scan model paths.
    root = root.resolve(strict=True)
    if not root.is_dir():
        raise ValueError("expected a JIT cache directory")
    files = {}
    for path in sorted(root.rglob("*")):
        if path.is_symlink():
            continue
        if path.is_file():
            stat = path.stat()
            files[path.relative_to(root).as_posix()] = [stat.st_size, stat.st_mtime_ns]
    return dict(files=files, total_bytes=sum(v[0] for v in files.values()))


def cache_reuse(before, after, observed_reads, *, hits=None, misses=None):
    unchanged = {name for name, info in before["files"].items() if after["files"].get(name) == info}
    confirmed = sorted(unchanged.intersection(observed_reads))
    counts = (hits, misses)
    if counts != (None, None) and any(type(n) is not int or n < 0 for n in counts):
        raise ValueError("report both native counters from the same startup window")
    return dict(before_bytes=before["total_bytes"], after_bytes=after["total_bytes"],
                unchanged_files=len(unchanged), confirmed_reads=confirmed,
                native_hits=hits, native_misses=misses,
                native_hit_rate=hits / (hits + misses) if hits is not None and hits + misses else None)


def long_request(fixture, model, model_len):
    tokens = fixture["input_tokens"]
    output_budget = fixture["max_tokens"]
    if not isinstance(tokens, list) or any(type(token) is not int or token < 0 for token in tokens):
        raise ValueError("expected token IDs from the exact model tokenizer")
    if type(output_budget) is not int or output_budget <= 0 or not 32768 <= len(tokens) <= model_len - output_budget:
        raise ValueError("long prompt and output allowance must fit max_model_len")
    return dict(model=model, prompt=tokens, max_tokens=output_budget, temperature=0,
                return_token_ids=True, stream=False)


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("plan", type=Path)
    cli.add_argument("model", choices="KGD")
    cli.add_argument("--overlay-manifest", required=True, type=Path)
    cli.add_argument("--store", action="store_true")
    cli.add_argument("--change", action="append", choices=FEATURES, default=[])
    cli.add_argument("--context-len", type=int, default=CONTEXT_TARGET)
    cli.add_argument("--output", required=True, type=Path)
    args = cli.parse_args()
    sha = hashlib.sha256(args.overlay_manifest.read_bytes()).hexdigest()
    plan = candidate(read(args.plan), args.model, args.change, sha, store=args.store, context_len=args.context_len)
    with args.output.open("x", encoding="utf-8") as stream:
        json.dump(plan, stream, indent=2)
        stream.write("\n")


if __name__ == "__main__":
    main()

