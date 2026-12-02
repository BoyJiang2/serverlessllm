"""Run one Kimi P→D gold request and qualify the measured transfer."""

import argparse
import json
import re
import time
from pathlib import Path
from urllib.error import HTTPError

from pd_router import DIRECT, forward

P = "http://@@P_ADDRESS@@:25100"
D = "http://@@D_ADDRESS@@:25200"
ROUTER = "http://127.0.0.1:25080"
REPO = Path(__file__).resolve().parent


def metric(text, name, label=None):
    return sum(
        float(line.split()[-1])
        for line in text.splitlines()
        if re.match(re.escape(name) + r"[\s{]", line)
        and (label is None or label in line.split()[0])
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("run_id")
    parser.add_argument("local_run", type=Path)
    parser.add_argument("ready_deadline", type=int)
    parser.add_argument("--label", choices=("cold", "warm"))
    cfg = parser.parse_args()
    run = cfg.local_run

    def get(url):
        with DIRECT.open(url, timeout=4) as response:
            return response.read().decode()

    for endpoint in (P + "/health", D + "/health", ROUTER + "/healthcheck"):
        while time.time() < cfg.ready_deadline:
            try:
                get(endpoint)
                break
            except OSError:
                time.sleep(2)
        else:
            raise RuntimeError(f"Health check timed out for {endpoint}")

    sample = json.loads((REPO / "configs/fixtures/kimi-reference-probe.json").read_text())
    request_id = cfg.run_id + "-Kimi-560"
    if cfg.label:
        request_id += "-" + cfg.label
    body = {
        "model": "/mnt/raid/models/Kimi-K2.6",
        "prompt": sample["input_tokens"],
        "temperature": 0,
        "max_tokens": 16,
        "return_token_ids": True,
        "stream": False,
    }
    assert len(body["prompt"]) == 560
    (run / "probe-request.json").write_text(json.dumps(dict(request_id=request_id, **body)))
    pre = get(D + "/metrics")
    (run / "D-metrics-before.prom").write_text(pre)
    start_ns = time.time_ns()
    start_mono = time.monotonic_ns()
    (run / "request-begin-monotonic-ns").write_text(str(start_mono))
    try:
        response = forward(ROUTER, "/v1/completions", body, request_id, 240)
    except HTTPError as error:
        (run / "probe-http-error.json").write_text(json.dumps({
            "status": error.code, "body": error.read().decode(errors="replace")}, ensure_ascii=False))
        raise
    end_ns = time.time_ns()
    end_mono = time.monotonic_ns()
    (run / "probe-response.json").write_text(json.dumps(response, ensure_ascii=False))
    choice = response["choices"][0]
    got = {
        "content": choice["text"],
        "token_ids": choice["token_ids"],
        "finish_reason": choice["finish_reason"],
        "completion_tokens": response["usage"]["completion_tokens"],
        "prompt_tokens": response["usage"]["prompt_tokens"],
    }
    names = {
        "rdma_bytes": ("vllm:nixl_bytes_transferred_sum", None),
        "transfers": ("vllm:nixl_bytes_transferred_count", None),
        "descriptors": ("vllm:nixl_num_descriptors_sum", None),
        "errors": ("vllm:nixl_num_failed_transfers_total", None),
        "external_kv_tokens": ("vllm:prompt_tokens_by_source_total", 'source="external_kv_transfer"'),
        "local_cache_tokens": ("vllm:prompt_tokens_by_source_total", 'source="local_cache_hit"'),
        "computed_tokens": ("vllm:prompt_tokens_by_source_total", 'source="computed"'),
    }
    for _ in range(8):
        post = get(D + "/metrics")
        delta = {key: metric(post, *field) - metric(pre, *field) for key, field in names.items()}
        if delta["rdma_bytes"] > 0 and delta["external_kv_tokens"] > 0:
            break
        time.sleep(1)
    (run / "D-metrics-after.prom").write_text(post)
    passed = (
        got == sample["expected"]
        and min(delta["rdma_bytes"], delta["transfers"], delta["descriptors"]) > 0
        and delta["errors"] == delta["local_cache_tokens"] == 0
        and 512 <= delta["external_kv_tokens"] <= 560
        and delta["external_kv_tokens"] + delta["computed_tokens"] == 560
    )
    receipt_phase = ("1C" if re.fullmatch(r"PD-1C-\d{8}T\d{6}Z", cfg.run_id) else "1B") if cfg.label else "1A"
    receipt = dict(run_id=cfg.run_id, request_id=request_id, phase=receipt_phase, case=cfg.label, passed=passed,
                   expected=sample["expected"], actual=got, decode_metrics_delta=delta,
                   request_wall_ns=start_ns, response_wall_ns=end_ns, request_monotonic_ns=start_mono,
                   response_monotonic_ns=end_mono)
    (run / "probe-receipt.json").write_text(json.dumps(receipt, indent=2, ensure_ascii=False))
    print(json.dumps(receipt, ensure_ascii=False))
    if not passed:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
