"""Qualify the Kimi 1A request using native per-rank logs and measured release."""

import argparse
import hashlib
import json
import re
from pathlib import Path


def require(ok, message):
    if not ok:
        raise ValueError(message)


def qualify(root, decode_log):
    probe = json.loads((root / "probe-receipt.json").read_text())
    request_id = probe["request_id"]
    run_id = probe["run_id"]
    require(root.name == run_id and run_id.startswith("PD-1A-"), "incorrect run source")
    require(probe["passed"] and (root / "controller-exit").read_text().strip() == "0",
            "route or controller failed")
    router_rows = [json.loads(line) for line in (root / "router.log").read_text().splitlines()
                   if line.startswith("{")]
    route = [row for row in router_rows if row["request_id"] == request_id]
    require([row["event"] for row in route] ==
            ["router_request", "prefill_transfer_ready", "decode_response"],
            "incomplete or repeated router request")
    _, ready, response = route
    required_engine = run_id + "-P-K"
    require(ready["remote_engine_id"] == required_engine and ready["remote_request_id"],
            "P connector did not return the expected producer metadata")
    p = (root / "worker-P.log").read_text(errors="replace")
    d = decode_log.read_text(errors="replace")
    require(f"NIXLConnector request_finished({ready['remote_request_id']})" in p,
            "P scheduler request ID missing in native log")
    require(response["decode_response_id"] == ready["prefill_response_id"],
            "P/D completion IDs differ")
    reads = re.findall(
        r"Worker_TP(\d+)[^\n]*Remote agent " + re.escape(required_engine) +
        r" available, calling _read_blocks on remote rank (\d+) with remote block size (\d+) for req (\S+)", d)
    reads = [(int(local), int(peer), int(size)) for local, peer, size, req in reads
             if req == ready["remote_request_id"]]
    require(len(reads) == 8 and {(local, peer) for local, peer, _ in reads} == {(r, r) for r in range(8)},
            f"expected matching D/P pairs at all 8 ranks, got {reads}")
    sizes = {size for _, _, size in reads}
    require(len(sizes) == 1, "D reported inconsistent P block sizes")
    block_size = sizes.pop()
    blocks, = ready["remote_block_ids"]
    stats = probe["decode_metrics_delta"]
    require(stats["transfers"] == len(reads) and stats["rdma_bytes"] > 0
            and stats["errors"] == stats["local_cache_tokens"] == 0
            and 0 < stats["external_kv_tokens"] <= block_size * len(blocks)
            and 0 <= stats["computed_tokens"] <= block_size,
            "D completed transfer/blocks or token source failed")
    release = json.loads((root / "release-both.json").read_text())
    require(release["passed"] and release["common_zero_seconds"] >= 60, "release failed")
    memory = json.loads((root / "memory-both.json").read_text())
    require(isinstance(memory, dict) and memory, "missing bilateral memory audit")
    files = [root / name for name in ("probe-receipt.json", "router.log", "worker-P.log",
             "release-both.json", "memory-both.json", "D-metrics-before.prom", "D-metrics-after.prom")]
    files.append(decode_log)
    return dict(run_id=run_id, phase="1A", qualified=True, request_id=request_id,
                prefill_engine_request_id=ready["remote_request_id"],
                decode_response_id=response["decode_response_id"],
                peer_transfer_ranks=[dict(decode=local,prefill=peer) for local,peer,_ in sorted(reads)],
                p_logical_blocks=blocks, p_logical_block_size=block_size,
                d_metrics_delta=stats, gold=probe["actual"], release=release,
                artifacts={path.name: dict(bytes=path.stat().st_size,
                    sha256=hashlib.sha256(path.read_bytes()).hexdigest()) for path in files})


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("run", type=Path)
    parser.add_argument("--decode-log", type=Path, required=True)
    args = parser.parse_args()
    print(json.dumps(qualify(args.run, args.decode_log), indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()
