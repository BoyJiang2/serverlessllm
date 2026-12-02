"""Verify an isolated v7 prefix-on return request using existing PD receipts."""
import argparse
from hashlib import sha256
import json
import math
from pathlib import Path
import re

from v7_prepare import read

SOURCE = "vllm:prompt_tokens_by_source_total"
SAMPLE = re.compile(rf'^{re.escape(SOURCE)}\{{([^}}]*)\}}\s+(\S+)(?:\s+\S+)?\s*$')
LOCAL = re.compile(r'(?:^|,)source="local_cache_hit"(?:,|$)')


def persist_prefill_window(output, request, router_rows, before, after):
    before_started, before_completed, before_text = before
    after_started, after_completed, after_text = after
    if not (before_started <= before_completed <= request["request_monotonic_ns"]
            <= request["response_monotonic_ns"] <= after_started <= after_completed):
        raise ValueError("P metrics and request endpoints are out of order")
    routed = [r["request_id"] for r in router_rows if r["event"] == "router_request"
              and before_started <= r["monotonic_ns"] <= after_completed]
    with (output / "P-metrics-before.prom").open("x", encoding="utf-8") as f:
        f.write(before_text)
    with (output / "P-metrics-after.prom").open("x", encoding="utf-8") as f:
        f.write(after_text)
    receipt = dict(request_id=request["request_id"], isolated_router_request_ids=routed,
                   before_started_ns=before_started, before_completed_ns=before_completed,
                   after_started_ns=after_started, after_completed_ns=after_completed)
    with (output / "P-metrics-window.json").open("x", encoding="utf-8") as f:
        json.dump(receipt, f, indent=2)
        f.write("\n")
    if routed != [request["request_id"]]:
        raise ValueError("P metrics window included a different or overlapping routed request")


def p_local_cache_tokens(path):
    rows = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        match = SAMPLE.fullmatch(line)
        if match and LOCAL.search(match[1]):
            tags = match[1]
            value = float(match[2])
            if tags in rows or not math.isfinite(value) or value < 0 or not value.is_integer():
                raise ValueError("invalid P local_cache_hit counter")
            rows[tags] = int(value)
    if not rows:
        raise ValueError("P local_cache_hit series missing")
    return rows


def verify(step):
    probe = read(step / "probe/probe.json")
    host = read(step / "host-kv.json")
    route = read(step / "request-route.json")
    ranks = read(step / "decode-read-ranks.json")
    response = read(step / "probe/response.json")
    receipt = read(step / "probe/P-metrics-window.json")
    rid = probe["request_id"]
    native = host["engine_request_id"]
    if [r["event"] for r in route] != ["router_request", "prefill_transfer_ready", "decode_response"]:
        raise ValueError("route events are missing or out of order")
    if (any(r["request_id"] != rid for r in route) or route[1]["remote_request_id"] != native
            or host["request_id"] != rid or route[-1]["decode_response_id"] != response["id"]
            or response["id"] != probe["response_id"] or probe["gold"] not in ("exact", "semantic")):
        raise ValueError("P H2D, NIXL and response do not identify the same request")
    copies = host["events"]["copies"]
    if (host["passed"] is not True or host["direction"] != "H2D" or host["host_hit_tokens"] != 512
            or host["devices"] != list(range(8)) or host["total_bytes"] <= 0
            or len(copies) != 8 or {r["device"] for r in copies} != {f"cuda:{rank}" for rank in range(8)}
            or sum(r["total_bytes"] for r in copies) != host["total_bytes"]
            or any((r["request_id"], r["event"], r["num_tokens"]) != (native, "MP_RETRIEVE_END", 512)
                   or r["total_bytes"] <= 0 for r in copies)):
        raise ValueError("request lacks eight-rank 512-token H2D proof")
    d = probe["transfer_metrics_delta"]
    decode_id = re.compile(rf'cmpl-{re.escape(rid)}(?:-0(?:-[0-9a-f]{{8}})?)?')
    if (d["local_cache_tokens"] != 0 or d["computed_tokens"] != 0 or d["errors"] != 0
            or d["external_tokens"] != 560 or d["rdma_bytes"] <= 0
            or len(ranks) != 8 or {r["local_rank"] for r in ranks} != set(range(8))
            or any(r["request_id"] not in (rid, native) and not decode_id.fullmatch(r["request_id"])
                   for r in ranks)):
        raise ValueError("request lacks cross-host NIXL or D zero-local proof")
    if (receipt["request_id"] != rid or receipt["isolated_router_request_ids"] != [rid]
            or not receipt["before_completed_ns"] <= probe["request_monotonic_ns"]
            <= probe["response_monotonic_ns"] <= receipt["after_started_ns"]):
        raise ValueError("P counter window is not exclusive to this request")
    before = p_local_cache_tokens(step / "probe/P-metrics-before.prom")
    after = p_local_cache_tokens(step / "probe/P-metrics-after.prom")
    if before != after:
        raise ValueError("P local GPU prefix counter changed during the return request")
    return dict(passed=True, request_id=rid, native_request_id=native, p_host_h2d_tokens=512,
                p_local_cache_tokens=0, d_local_cache_tokens=0, d_computed_tokens=0, rdma_bytes=d["rdma_bytes"])


def verify_round(root, metrics_delta):
    from v7_phase_a import PREFIX_RE

    run = root.name
    if not PREFIX_RE.fullmatch(run):
        raise ValueError("expected a v7 prefix probe archive")
    model = run.split("-")[5]
    sources = {}

    def read_evidence(name):
        raw = (root / name).read_bytes()
        sources[name] = sha256(raw).hexdigest()
        return raw

    result = json.loads(read_evidence("result.json"))
    release = result["release"]
    memory = result["memory"]
    if (result["run_id"] != run or result["baseline"] != "B2" or result["closure_model"] != model
            or result["passed"] is not True or result["errors"] or result["expected_segments"] != 2
            or len(result["segments"]) != 2 or release["run_id"] != run or release["passed"] is not True
            or release["common_zero_seconds"] < 60 or memory["run_id"] != run
            or memory["attribution_complete"] is not True):
        raise ValueError("prefix round lacks both accepted segments or verified dual-host release")

    engines = {}
    for role in ("P", "D"):
        plan = json.loads(read_evidence(f"plan-{role}.json"))
        worker = plan["workers"][model]
        engine = worker["engine"]
        if (plan["role"] != role or plan["run_id"] != run
                or plan["v7_probe"]["kind"] != "v7-stage-a-prefix-on"
                or engine["enable_prefix_caching"] is not True
                or engine["kv_transfer_config"]["engine_id"] != f"{run}-{role}-{model}"):
            raise ValueError("prefix flag is not bound to this role and engine")
        engines[role] = dict(image_id=worker["image_id"],
                             jit_cache=plan["v7_probe"]["cache_mount"]["source"])

    for index, action in enumerate(("load_safetensors_cold", "wake_checkpoint_same_worker")):
        prefix = f"{index:02d}-{model}"
        segment = json.loads(read_evidence(f"{prefix}/segment-result.json"))
        if (segment != result["segments"][index] or segment["action"] != action or segment["step"] != index
                or segment["model"] != model):
            raise ValueError("prefix segment is outside the recorded cold/wake sequence")
        before = read_evidence(f"{prefix}/probe/D-metrics-before.prom").decode()
        after = read_evidence(f"{prefix}/probe/D-metrics-after.prom").decode()
        probe = json.loads(read_evidence(f"{prefix}/probe/probe.json"))
        if metrics_delta(before, after) != probe["transfer_metrics_delta"]:
            raise ValueError("Decode metric delta differs from original scrape")

    prefix = f"01-{model}"
    witnessed = verify(root / prefix)
    stored = json.loads(read_evidence(f"{prefix}/v7-prefix-return.json"))
    if stored != witnessed:
        raise ValueError("stored prefix decision differs from raw evidence")
    for name in ("host-kv.json", "request-route.json", "decode-read-ranks.json", "probe/response.json",
                 "probe/P-metrics-window.json", "probe/P-metrics-before.prom", "probe/P-metrics-after.prom"):
        read_evidence(f"{prefix}/{name}")
    for name in ("release-both.json", "release-P.txt", "release-D.txt", "memory-both.json"):
        read_evidence(name)
    return dict(run_id=run, model=model, common_zero_seconds=release["common_zero_seconds"],
                role_engines=engines, return_request=witnessed, source_sha256=sources)


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("path", type=Path, help="wake step, or entire accepted prefix run with --archive")
    cli.add_argument("--archive", action="store_true")
    cli.add_argument("--output", type=Path)
    args = cli.parse_args()
    if args.archive:
        from v6_probe import metrics_delta

        data = verify_round(args.path, metrics_delta)
    else:
        data = verify(args.path)
    if args.output:
        with args.output.open("x", encoding="utf-8") as stream:
            json.dump(data, stream, indent=2)
            stream.write("\n")
    else:
        print(json.dumps(data))

