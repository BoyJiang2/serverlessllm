"""Seal the v7 B2 candidate from completed Phase A evidence on @@P_HOST@@."""
import argparse
from datetime import datetime, timezone
from hashlib import sha256
import json
from pathlib import Path
import subprocess
import sys


BASE = Path("@@VOLUME_2@@@@ACCOUNT_SUFFIX@@/pd-1p1d-baselines")
HOME_RECEIPTS = Path("@@PROJECTS_ROOT@@/pd-1p1d-baselines/receipts")
CODES = ("K", "G", "D")
ROLES = ("P", "D")


def read(path):
    return json.loads(path.read_bytes())


def only(root, pattern):
    paths = sorted(root.glob(pattern))
    if len(paths) != 1:
        raise ValueError(f"expected one qualified source for {pattern}, observed {len(paths)}")
    return paths[0]


def add_bytes(root, name, data, pin=None):
    observed = sha256(data).hexdigest()
    if pin and observed != pin:
        raise ValueError(f"source evidence changed: {name}")
    target = root / name
    if target.exists():
        if target.read_bytes() != data:
            raise ValueError(f"existing evidence differs: {name}")
    else:
        with target.open("xb") as stream:
            stream.write(data)
    return dict(path=name, sha256=observed)


def add_file(root, name, source, pin=None):
    return add_bytes(root, name, source.read_bytes(), pin)


def add_json(root, name, data):
    return add_bytes(root, name, (json.dumps(data, sort_keys=True, indent=2) + "\n").encode())


def mount_pins(worker):
    pins = []
    for mount in worker["mounts_ro"]:
        source = Path(mount["source"]).resolve(strict=True)
        row = dict(source=str(source), target=mount["target"], directory=source.is_dir())
        if source.is_file() and source.stat().st_size <= 16 * 1024 * 1024:
            row["sha256"] = sha256(source.read_bytes()).hexdigest()
        pins.append(row)
    return pins


def runtime_record(root, sources, runtime_pin, code, role, candidate, transport, ssh):
    model = candidate["workers"][code]
    index = 1 if code == "G" else 0
    meta = sources / f"{role}-{index}.json"
    image = read(meta)
    if image["role"] != role or image["image"] != model["image_id"]:
        raise ValueError(f"fixed image metadata differs for {role}/{code}")
    ucx_meta = sources / f"{role}-{'glm-ucx' if code == 'G' else 'kv-cached-deps'}.json"
    deps = read(ucx_meta)
    if deps["role"] != role:
        raise ValueError(f"dependency record belongs to another role: {role}")
    if code == "G":
        wheels = deps["wheels"]
        if (deps["image"] != image["image"] or set(wheels) != {"nixl-cu12", "nixl-cu13"}
                or len({(w["nixl"], w["ucx"], w["sha256"]) for w in wheels.values()}) != 1):
            raise ValueError("GLM CUDA wheels do not agree on the pinned UCX library")
        nixl, ucx = wheels["nixl-cu13"]["nixl"], wheels["nixl-cu13"]["ucx"]
        lmcache = image["packages"]["lmcache"]
    else:
        nixl, ucx = deps["nixl"]["version"], deps["ucx"]["version"]
        lmcache = deps["lmcache"]["version"] if role == "P" else "not installed on Decode"
    if role == "P":
        mounts = mount_pins(model)
    else:
        mounts = json.loads(ssh("@@D_ADDRESS@@", ["python3", "-B", __file__, "--mount-pins"], data=json.dumps(model)))
    overlay = add_json(root, f"{code}-{role}-mount-pins.json", dict(runtime_sha256=runtime_pin, mounts=mounts))
    engine = model["engine"]
    return dict(vllm=image["packages"]["vllm"], lmcache=lmcache, nixl=nixl, ucx=ucx, overlay=overlay,
                image_metadata=add_file(root, f"{code}-{role}-image-packages.json", meta),
                dependency_metadata=add_file(root, f"{code}-{role}-ucx.json", ucx_meta),
                kv_layout=dict(cache_dtype=engine.get("kv_cache_dtype", "auto"), model_dtype=engine["dtype"],
                               block_size_override=engine.get("block_size"), transport=transport,
                               confirmation="effective layout rechecked in the B2 production closure"))


def assemble(runtime, queue, facts, target):
    sys.path[:0] = [str(queue), str(runtime)]
    from v7_probe_queue import cases, ssh, state
    from v7_phase_a import B2_AGENTS_SHA256, B2_CANDIDATE, check_b2_gsm8k_reference, prepare_production_candidate
    from v6_plan import MATRIX, make_plan

    if state(queue)["status"] != "awaiting_configuration_lock":
        raise ValueError("required Phase A probes have not all qualified")
    subprocess.run(["sha256sum", "-c", "--quiet", "SHA256SUMS"], cwd=runtime, check=True)
    subprocess.run(["sha256sum", "-c", "--quiet", "SHA256SUMS.full"], cwd=facts, check=True)
    pending = {name: (path, run) for name, _, _, path, run in cases(queue)}
    candidate_name = target.name + ".pending"
    target.mkdir()
    receipts = BASE / "receipts"
    graph_source = only(receipts, "PD-V7-GRAPH-QUALIFICATION-*.json")
    graph = read(graph_source)
    graph_ref = add_file(target, "graph.json", graph_source)
    device = add_file(target, "gpu-budget-audit.json", only(receipts, "PD-V7-GPU-BUDGET-AUDIT-*.json"))
    gsm = add_file(target, "gsm8k-reference.json", only(receipts, "PD-V7-GSM8K-REFERENCE-AUDIT-*.json"))
    thresholds = {code: item["correct"] for code, item in
                  check_b2_gsm8k_reference((target / gsm["path"]).read_bytes(), gsm["sha256"]).items()}
    runtime_pin = sha256((runtime / "SHA256SUMS").read_bytes()).hexdigest()
    models = {}
    for code in CODES:
        context_source = only(receipts, f"PD-V7-CONTEXT-{code}-QUALIFICATION-*.json")
        context_ref = add_file(target, f"{code}-context.json", context_source)
        context = read(context_source)
        prefix = add_file(target, f"{code}-prefix.json", only(receipts, f"PD-V7-PREFIX-QUALIFICATION-{code}-*.json"))
        jit = add_file(target, f"{code}-jit.json", only(HOME_RECEIPTS, f"PD-V7-JIT-CACHE-{code}-*.json"))
        graph_root = BASE / "runs" / graph["models"][code]["run_id"]
        case, run = pending[f"concurrency-{code}"]
        proof = read(case / "queue-verified.json")
        raw = BASE / "runs" / run
        if proof["status"] != "passed" or proof["run_id"] != run:
            raise ValueError(f"missing passing concurrency probe: {code}")
        features = {
            "jit": dict(status="verified", evidence=jit),
            "graph": dict(status="verified", evidence=graph_ref),
            "prefix": dict(status="verified", evidence=prefix),
            "context": dict(status="verified", evidence=context_ref),
            "batch": dict(status="enabled_in_closure"),
            "kv_layout": dict(status="enabled_in_closure"),
            "concurrency": dict(
                status="verified",
                evidence=add_file(target, f"{code}-concurrency.json", raw / f"00-{code}/concurrency/concurrency.json"),
                result=add_file(target, f"{code}-concurrency-result.json", raw / "result.json", proof["result_sha256"]),
                plans={role: add_file(target, f"{code}-concurrency-plan-{role}.json", raw / f"plan-{role}.json")
                       for role in ROLES},
            ),
        }
        transport = add_file(target, f"{code}-verified-remote-kv.json", graph_root / f"01-{code}/decode-read-ranks.json")
        sibling = facts.parent
        if code == "G":
            raw_budget = only(sibling, "PD-V7-GLM53-DECODE-TP1-DP8-BUDGET-GATE-*.json")
            source = add_file(target, "G-resident-weight-source.json", raw_budget)
            proof = read(raw_budget) | {"sources": dict(replicated_layout=source, sharded_layout=source, devices=device)}
            features["parallel"] = dict(status="fallback", reason="rank-local conservative weight bound exceeds .72",
                                        failure=add_json(target, "G-parallel-failure.json", proof) | {"kind": "physical_budget"})
            failed = only(receipts, "PD-V7-CONTEXT-G-STARTUP-FAILURE-20261127T134149Z.json")
            features["context"].update(status="fallback", reason="larger native context failed the dynamic KV budget gate",
                                       failure=add_file(target, "G-context-failure.json", failed))
        else:
            native = only(sibling, f"PD-V7-{'KIMI' if code == 'K' else 'V4'}-DECODE-TP1-DP8-STATIC-REJECTION-*.json")
            features["parallel"] = dict(status="fallback", reason="pinned native Decode TP8 publication and lifecycle contract",
                                        failure=add_file(target, f"{code}-parallel-failure.json", native)
                                        | {"kind": "pinned_source_cpu_rejection"})
        eagle = False
        if code == "K":
            parsers = only(receipts, "PD-V7-PARSERS-K-QUALIFICATION-*.json")
            features["parsers"] = dict(status="verified", evidence=add_file(target, "K-parsers.json", parsers))
            case, run = pending["eagle-K"]
            probe = read(case / "queue-verified.json")
            raw = BASE / "runs" / run
            eagle = probe["status"] == "passed"
            if eagle:
                features["eagle3"] = dict(
                    status="verified", evidence=add_file(target, "K-eagle.json", raw / "01-K/eagle3/speculation.json"),
                    result=add_file(target, "K-eagle-result.json", raw / "result.json", probe["result_sha256"]),
                )
            elif probe["status"] == "fallback":
                proof = probe | {"sources": {key: add_file(target, f"K-eagle-{key}", BASE / ref["path"], ref["sha256"])
                                              for key, ref in probe["sources"].items()}}
                features["eagle3"] = dict(status="fallback", reason=probe["first_error"],
                                          failure=add_json(target, "K-eagle-failure.json", proof))
            else:
                raise ValueError("no accepted EAGLE3 verdict")

        row = dict(features=features, plans={}, runtime={})
        for role in ROLES:
            draft = prepare_production_candidate(read(graph_root / f"plan-{role}.json"), context, runtime_pin,
                                                 eagle3=eagle and role == "D")
            row["plans"][role] = add_json(target, f"{code}-plan-{role}.json", draft)
            row["runtime"][role] = runtime_record(target, facts, runtime_pin, code, role, draft, transport, ssh)
        if code == "D":
            row["gpu_budget_audit"] = device
        models[code] = row

    lock = dict(protocol="v7-b2-config-lock", status=B2_CANDIDATE, agents_sha256=B2_AGENTS_SHA256,
                matrix_sha256=sha256(MATRIX.read_bytes()).hexdigest(), models=models,
                gsm8k=dict(reference=gsm, minimum_correct=thresholds))
    entry = add_json(target, candidate_name, lock)
    run = "PD-V6-B2-V7B-CLOSURE-" + datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    shared = HOME_RECEIPTS / target.name
    if shared.exists():
        raise FileExistsError(shared)
    staging = HOME_RECEIPTS / f".{target.name}.pending"
    staging.mkdir()
    for artifact in sorted(target.iterdir()):
        add_file(staging, artifact.name, artifact)
    shared_lock = staging / candidate_name
    for role in ROLES:
        plan = make_plan(read(MATRIX), "S1", role, run, "B2",
                         config_lock=shared_lock, config_lock_sha256=entry["sha256"])
        if plan["v7_config_lock_sha256"] != entry["sha256"]:
            raise ValueError("production launch planner did not carry the configuration lock pin")
        if role == "D":
            remote = json.loads(ssh("@@D_ADDRESS@@", [
                "python3", "-B", runtime / "v6_local_worker.py", "plan", run, "S1",
                "--config-lock", shared_lock, "--config-lock-sha256", entry["sha256"],
            ], timeout=75))
            if remote != plan:
                raise ValueError("Decode rendered a different plan from the shared-lock bytes")
    path = target / f"{target.name}.json"
    (staging / candidate_name).rename(staging / path.name)
    staging.rename(shared)
    (target / candidate_name).rename(path)
    print(json.dumps(dict(lock=str(shared / path.name), archive=str(path),
                          sha256=entry["sha256"], production_closure_pending=True)), flush=True)


def main():
    if sys.argv[1:] == ["--mount-pins"]:
        print(json.dumps(mount_pins(json.load(sys.stdin))), flush=True)
        return
    args = argparse.ArgumentParser(description=__doc__)
    args.add_argument("--runtime", type=Path, required=True)
    args.add_argument("--queue", type=Path, required=True)
    args.add_argument("--image-metadata", type=Path, required=True)
    args.add_argument("--output", type=Path, required=True)
    a = args.parse_args()
    if not a.output.name.startswith("PD-V7-CONFIG-LOCK-") or a.output.parent != BASE / "receipts":
        args.error("use a fresh PD-V7-CONFIG-LOCK directory in the Prefill receipt root")
    assemble(a.runtime, a.queue, a.image_metadata, a.output)


if __name__ == "__main__":
    main()
