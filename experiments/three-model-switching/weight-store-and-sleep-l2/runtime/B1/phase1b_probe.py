"""Route two identical Kimi requests and qualify native Host KV observations."""

import json
import subprocess
import sys
import time
from pathlib import Path

from phase1b_verify_lmcache import check_request, record_sets, verify, window

SHARED = Path(__file__).resolve().parent


def route_case(run_id, root, deadline, label):
    destination = root / label
    destination.mkdir()
    subprocess.run([sys.executable, "-B", str(SHARED / "phase1a_probe.py"),
                    run_id, str(destination), str(deadline), "--label", label],
                   check=True, timeout=max(1, deadline + 240 - time.time()))
    receipt = json.loads((destination / "probe-receipt.json").read_text())
    router_id = receipt["request_id"]
    joint = [json.loads(line) for line in (root / "router.log").read_text().splitlines()
             if line.startswith("{")]
    metadata, = [row for row in joint if row["event"] == "prefill_transfer_ready"
                 and row["request_id"] == router_id]
    assert metadata["remote_block_ids"] and metadata["remote_request_id"]
    return destination, router_id, metadata["remote_request_id"], receipt["request_monotonic_ns"]


def wait_native(root, light, cold=None):
    destination, router_id, engine_id, begin = light
    last = None
    for _ in range(90):
        end = time.monotonic_ns()
        probe = window((router_id, engine_id, begin, end))
        pool = root / "lmcache"
        try:
            if cold is None:
                # 冷请求先排空并验证提交，暖请求不能早于该证据窗口。
                sets, _ = record_sets(pool, probe, ("", "__future__", end + 1, end + 2))
                result = check_request(sets, probe, False)
            else:
                result = verify(pool, cold, probe)
        except (AssertionError, ValueError, OSError, KeyError) as exc:
            last = exc
            time.sleep(1)
            continue
        (destination / "lmcache-verification.json").write_text(json.dumps(result, indent=2))
        return probe
    raise RuntimeError(f"LMCache evidence did not qualify for {router_id}") from last


def verify_same_request(root):
    bodies = [json.loads((root / label / "probe-request.json").read_text())
              for label in ("cold", "warm")]
    for body in bodies:
        body.pop("request_id")
    assert bodies[0] == bodies[1]


def main():
    run_id, path, deadline = sys.argv[1:]
    root = Path(path)
    cold = wait_native(root, route_case(run_id, root, int(deadline), "cold"))
    warm = wait_native(root, route_case(run_id, root, int(deadline), "warm"), cold)
    verify_same_request(root)
    (root / "phase1b-probe-pair.json").write_text(json.dumps(
        dict(run_id=run_id, passed=True, cold=cold, warm=warm), indent=2))


if __name__ == "__main__":
    main()
