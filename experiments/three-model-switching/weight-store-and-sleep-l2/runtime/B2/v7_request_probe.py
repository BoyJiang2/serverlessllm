"""Send a configured v7 request fixture through Router after GPU handoff."""
from argparse import ArgumentParser
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
import json
import math
import os
from pathlib import Path
import re
import threading
from time import monotonic_ns, sleep
from urllib.error import HTTPError, URLError
from urllib.request import Request, build_opener, ProxyHandler

from v7_prepare import CONTEXT_TARGET, long_request, read

GAUGE = re.compile(r'^vllm:num_requests_(running|waiting)\{([^}]*)\}\s+(\S+)(?:\s+\S+)?$')
ENGINE = re.compile(r'(?:^|,)engine="([0-9]+)"(?:,|$)')
SPEC_COUNTER = re.compile(r'^vllm:spec_decode_num_(drafts|draft_tokens|accepted_tokens)_total'
                          r'(\{[^}]*\})?\s+(\S+)(?:\s+\S+)?$')


def probe_kimi_parsers(forward, router, model, run_id, output, deadline_ns):
    tool = dict(type="function", function=dict(
        name="prism_echo", description="Echo a short test string.",
        parameters=dict(type="object", required=["text"], properties={"text": {"type": "string"}}),
    ))
    cases = {
        "reasoning": ("Which is larger, 9.11 or 9.9? Think it through first, then answer.",
                      dict(chat_template_kwargs={"thinking": True}, include_reasoning=True, max_tokens=1024)),
        "tool_call": ("Call the prism_echo function once with argument text set to verification. Do not answer in prose.",
                      dict(chat_template_kwargs={"thinking": False}, tool_choice="auto", tools=[tool], max_tokens=256)),
    }
    output.mkdir()
    for case, (prompt, options) in cases.items():
        request_id = f"{run_id}-kimi-{case}"
        body = dict(model=model, messages=[{"role": "user", "content": prompt}], temperature=0, stream=False, **options)
        started = monotonic_ns()
        receipt = dict(request_id=request_id, request=body, started_ns=started, passed=False)
        try:
            timeout = (deadline_ns - started) / 1e9
            if timeout <= 0:
                raise TimeoutError("deadline before Kimi parser request")
            reply = forward(router, "/v1/chat/completions", body, request_id, timeout)
            receipt["response"] = reply
            choice, = reply["choices"]
            message = choice["message"]
            if case == "reasoning":
                valid = (choice["finish_reason"] == "stop" and message["reasoning"].strip()
                         and message["content"].strip() and not message.get("tool_calls"))
            else:
                call, = message["tool_calls"]
                function = call["function"]
                valid = (choice["finish_reason"] == "tool_calls" and bool(call["id"]) and call["type"] == "function"
                         and function["name"] == tool["function"]["name"]
                         and json.loads(function["arguments"]) == {"text": "verification"})
            if not valid:
                raise ValueError(f"Kimi {case} parser did not return the expected completed structure")
            receipt["passed"] = True
        except HTTPError as error:
            receipt.update(http_status=error.code, response_body=error.read().decode(errors="replace"))
            raise
        except (ValueError, KeyError, AttributeError, TypeError, OSError) as error:
            receipt["error"] = f"{type(error).__name__}: {error}"
            raise
        finally:
            receipt["completed_ns"] = monotonic_ns()
            with (output / f"{case}.json").open("x", encoding="utf-8") as stream:
                json.dump(receipt, stream, indent=2, ensure_ascii=False)
                stream.write("\n")


def speculative_counters(text):
    totals = dict(drafts=0, draft_tokens=0, accepted_tokens=0)
    seen = set()
    for line in text.splitlines():
        match = SPEC_COUNTER.fullmatch(line)
        if match is None:
            continue
        name, labels, raw = match.groups()
        value = float(raw)
        if (name, labels) in seen or not math.isfinite(value) or value < 0 or not value.is_integer():
            raise ValueError("invalid speculative-decoding counter")
        seen.add((name, labels))
        totals[name] += int(value)
    if {name for name, _ in seen} != set(totals):
        raise ValueError("native speculative-decoding counter missing")
    return totals


def probe_kimi_speculation(forward, snapshot, router, decode, body, request_id, output, deadline_ns):
    output.mkdir()
    payload = body | dict(max_tokens=32, ignore_eos=True)
    evidence = dict(request_id=request_id, request=payload, passed=False)
    try:
        before = snapshot(decode, deadline_ns)
        (output / "D-before.prom").write_text(before, encoding="utf-8")
        baseline = speculative_counters(before)
        remaining = (deadline_ns - monotonic_ns()) / 1e9
        if remaining <= 0:
            raise TimeoutError("deadline before Kimi EAGLE3 request")
        reply = forward(router, "/v1/completions", payload, request_id, remaining)
        evidence["response"] = reply
        choice, = reply["choices"]
        if (choice["finish_reason"] != "length" or len(choice["token_ids"]) != 32
                or reply["usage"]["completion_tokens"] != 32
                or reply["usage"]["prompt_tokens"] != len(payload["prompt"])):
            raise ValueError("expected the complete 32-token speculation probe")
        metrics_deadline = min(deadline_ns, monotonic_ns() + 15 * 10**9)
        while True:
            after = snapshot(decode, metrics_deadline)
            try:
                current = speculative_counters(after)
            except ValueError:
                (output / "D-after.prom").write_text(after, encoding="utf-8")
                raise
            delta = {name: current[name] - initial for name, initial in baseline.items()}
            if delta["accepted_tokens"] > 0 or monotonic_ns() + 10**9 >= metrics_deadline:
                break
            sleep(0.25)
        (output / "D-after.prom").write_text(after, encoding="utf-8")
        evidence["native_counter_delta"] = delta
        if not (0 < delta["accepted_tokens"] <= delta["draft_tokens"] <= 4 * delta["drafts"]):
            raise ValueError("Decode did not prove native EAGLE3 proposals and acceptance")
        evidence["passed"] = True
    except HTTPError as error:
        evidence.update(http_status=error.code, response_body=error.read().decode(errors="replace"))
        raise
    except (ValueError, TypeError, KeyError, OSError) as error:
        evidence["error"] = f"{type(error).__name__}: {error}"
        raise
    finally:
        with (output / "speculation.json").open("x", encoding="utf-8") as stream:
            json.dump(evidence, stream, indent=2, ensure_ascii=False)
            stream.write("\n")


def payloads(fixtures, served_model, model_len, mode):
    bodies = []
    for index, fixture in enumerate(fixtures):
        length = fixture.get("expected_completion_tokens")
        load_only = (mode == "concurrency" and type(length) is int and length > 0
                     and length == fixture["max_tokens"] and fixture.get("finish_reason") == "length")
        if not load_only and not fixture.get("expected_text") and not fixture.get("expected_token_ids"):
            raise ValueError(f"fixture {index} lacks a gold check")
        if mode == "long":
            body = long_request(fixture, served_model, model_len)
        else:
            prompt = fixture["input_tokens"]
            limit = fixture["max_tokens"]
            if (not isinstance(prompt, list) or not prompt or
                    any(type(n) is not int or n < 0 for n in prompt) or
                    type(limit) is not int or not 0 < limit <= model_len - len(prompt)):
                raise ValueError(f"fixture {index} does not fit context")
            if mode == "host" and len(prompt) != 560:
                raise ValueError("Host KV fixtures must contain 560 actual input IDs")
            body = dict(model=served_model, prompt=prompt, max_tokens=limit, temperature=0,
                        return_token_ids=True, stream=False)
            if load_only:
                body["ignore_eos"] = True
        for option in ("seed", "top_p"):
            if option in fixture:
                body[option] = fixture[option]
        bodies.append(body)
    if not bodies:
        raise ValueError("at least one fixture is required")
    return bodies


def certify(fixture, payload, response):
    choice, = response["choices"]
    text = choice["text"]
    if fixture.get("strip_reasoning"):
        text = text.rsplit("</think>", 1)[-1]
    if (response["usage"]["prompt_tokens"] != len(payload["prompt"])
            or not isinstance(choice["token_ids"], list) or not choice["token_ids"]
            or ("finish_reason" in fixture and choice["finish_reason"] != fixture["finish_reason"])):
        return False
    if "expected_completion_tokens" in fixture:
        n = fixture["expected_completion_tokens"]
        if len(choice["token_ids"]) != n or response["usage"]["completion_tokens"] != n:
            return False
    return (("expected_token_ids" not in fixture or choice["token_ids"] == fixture["expected_token_ids"])
            and ("expected_text" not in fixture or text.strip() == fixture["expected_text"]))


def verify_context_archive(root, fixture_path):
    from v6_probe import metrics_delta, validate_transfer
    from v6_round import decode_reads, request_route
    from v7_phase_a import CONTEXT_RE, DYNAMIC_KV_RATIOS

    run = root.name
    context = CONTEXT_RE.fullmatch(run)
    if context is None:
        raise ValueError("expected a v7 context probe archive")
    model = run.split("-")[5]
    sources = {}

    def evidence(name):
        raw = (root / name).read_bytes()
        sources[name] = sha256(raw).hexdigest()
        return raw

    result = json.loads(evidence("result.json"))
    release = result["release"]
    if (result["run_id"] != run or result["closure_model"] != model or result["baseline"] != "B2"
            or result["passed"] is not True or result["errors"]
            or [(row["step"], row["model"], row["action"]) for row in result["segments"]]
            != [(0, model, "load_safetensors_cold"), (1, model, "wake_checkpoint_same_worker")]
            or release["run_id"] != run or release["passed"] is not True
            or release["common_zero_seconds"] < 60 or result["memory"]["attribution_complete"] is not True):
        raise ValueError("context run or dual-node release did not qualify")

    if json.loads(evidence("release-both.json")) != release:
        raise ValueError("release receipt differs from the run summary")
    for role in ("P", "D"):
        name = f"release-{role}.txt"
        evidence(name)
        if sources[name] != release["nodes"][role]["trace_sha256"]:
            raise ValueError("release trace hash differs from the node receipt")

    model_len = int(context["context_len"] or CONTEXT_TARGET)
    dynamic = context["dynamic_kv"] is not None
    budget = DYNAMIC_KV_RATIOS.get(context["dynamic_kv"])
    if budget == .90 and model != "D":
        raise ValueError("only V4 may use the approved .90 dynamic GPU budget")
    for role in ("P", "D"):
        plan = json.loads(evidence(f"plan-{role}.json"))
        engine = plan["workers"][model]["engine"]
        if (plan["role"] != role or plan["run_id"] != run or engine["max_model_len"] != model_len
                or engine["kv_transfer_config"]["engine_id"] != f"{run}-{role}-{model}"
                or (dynamic and (engine["gpu_memory_utilization"] != budget or "kv_cache_memory_bytes" in engine))):
            raise ValueError("configured context or KV budget differs from the run identity")

    fixture_bytes = fixture_path.read_bytes()
    fixture, = json.loads(fixture_bytes)
    step = f"00-{model}"
    long = f"{step}/long-context"
    def read_json(name):
        return json.loads(evidence(f"{long}/{name}"))

    probe = read_json("probe/probe.json")
    receipt = read_json("v7-long-context.json")
    request = read_json("probe/request.json")
    response = read_json("probe/response.json")
    request_id = f"{run}-00-{model}-long"
    served_model, = engine["served_model_name"]
    body, = payloads([fixture], served_model, model_len, "long")
    if (request != dict(request_id=request_id, **body) or probe["request_id"] != request_id
            or probe["response_id"] != response["id"] or not certify(fixture, body, response)):
        raise ValueError("long request fixture, response identity, or gold differs")

    before = evidence(f"{long}/probe/D-metrics-before.prom").decode()
    after = evidence(f"{long}/probe/D-metrics-after.prom").decode()
    transfer = metrics_delta(before, after)
    validate_transfer(transfer, len(body["prompt"]), require_no_compute=True)
    if transfer != probe["transfer_metrics_delta"] or transfer != receipt["transfer"]:
        raise ValueError("long context counters differ from original Decode scrapes")

    activation = json.loads(evidence(f"{step}/transition/activation.json"))
    raw_router = evidence("router.log").decode().splitlines()
    prefill = f"{run}-P-{model}"
    native, route = request_route([json.loads(row) for row in raw_router if row.startswith("{")],
                                  probe, activation, prefill)
    trace = read_json("trace-D.stdout")
    ranks = decode_reads(trace["log"], prefill, request_id, native, require_glm_proof=model == "G")
    duration = (probe["response_monotonic_ns"] - probe["request_monotonic_ns"]) / 1e9
    if (route != read_json("request-route.json") or ranks != read_json("decode-read-ranks.json")
            or trace["ok"] is not True or receipt["passed"] is not True
            or receipt["request_id"] != request_id or receipt["rank_count"] != len(ranks)
            or receipt["configured_max_model_len"] != model_len
            or duration <= 0 or duration != receipt["request_s"]
            or receipt["prompt_tokens"] != len(body["prompt"]) or receipt["gold"] != probe["gold"]):
        raise ValueError("archived long context receipt differs from native routing or transfer evidence")
    return dict(run_id=run, model=model, dynamic_kv=dynamic, **receipt,
                common_zero_seconds=release["common_zero_seconds"],
                fixture_sha256=sha256(fixture_bytes).hexdigest(), source_sha256=sources)


def submit(job, *, url, run, token, deadline_ns, barrier, output):
    index, (fixture, payload) = job
    request_id = f"{run}-{index:04d}"
    options = {"Content-Type": "application/json", "X-Request-Id": request_id}
    if token:
        options["Authorization"] = f"Bearer {token}"
    request = Request(url, json.dumps(payload).encode(), headers=options)
    opener = build_opener(ProxyHandler({}))
    barrier.wait(timeout=max(0, (deadline_ns - monotonic_ns()) / 1e9))
    started = monotonic_ns()
    status = raw = echoed = error = None
    try:
        timeout = (deadline_ns - started) / 1e9
        if timeout <= 0:
            raise TimeoutError("deadline before dispatch")
        with opener.open(request, timeout=timeout) as response:
            status, raw, echoed = response.status, response.read(), response.headers.get("X-Request-Id")
    except HTTPError as exc:
        status, raw, echoed = exc.code, exc.read(), exc.headers.get("X-Request-Id")
    except OSError as exc:
        error = str(exc)
    received = monotonic_ns()
    if raw is not None:
        with (output / f"{request_id}-body.bin").open("xb") as stream:
            stream.write(raw)
    try:
        correct = status == 200 and echoed == request_id and certify(fixture, payload, json.loads(raw))
    except (ValueError, KeyError, IndexError, TypeError):
        correct = False
    return dict(request_id=request_id, sent_ns=started, received_ns=received, status=status,
                echoed_request_id=echoed, correct=correct, transport_error=error,
                prompt_tokens=len(payload["prompt"]), max_tokens=payload["max_tokens"])


def scheduler_gauges(text):
    engines = {}
    for line in text.splitlines():
        match = GAUGE.fullmatch(line)
        if match is None:
            continue
        key, labels, value = match.groups()
        engine = ENGINE.search(labels)
        if engine is None:
            raise ValueError("scheduler gauge lacks an engine ID")
        count = float(value)
        row = engines.setdefault(engine[1], {})
        if key in row or not math.isfinite(count) or count < 0 or not count.is_integer():
            raise ValueError("invalid scheduler gauge")
        row[key] = int(count)
    if not engines or any(set(row) != {"running", "waiting"} for row in engines.values()):
        raise ValueError("scheduler running or waiting gauge missing")
    return engines


def observe_scheduler(url, stop, output):
    opener = build_opener(ProxyHandler({}))
    with output.open("x", encoding="utf-8") as out:
        while True:
            started = monotonic_ns()
            try:
                with opener.open(url.rstrip("/") + "/metrics", timeout=3) as response:
                    text = response.read().decode()
                sample = dict(engines=scheduler_gauges(text), raw_gauges=[line for line in text.splitlines()
                                                                        if GAUGE.fullmatch(line)])
            except (OSError, ValueError, TypeError) as e:
                sample = dict(error=f"{type(e).__name__}: {e}")
            row = dict(started_ns=started, completed_ns=monotonic_ns(), **sample)
            out.write(json.dumps(row) + "\n")
            out.flush()
            if stop.wait(0.25):
                break


def scheduler_summary(output, roles, results):
    start = min(row["sent_ns"] for row in results)
    end = max(row["received_ns"] for row in results)
    summary = {}
    for role in roles:
        with (output / f"scheduler-{role}.jsonl").open(encoding="utf-8") as stream:
            rows = [json.loads(line) for line in stream]
        good = [r["engines"] for r in rows if "engines" in r and start <= r["started_ns"] <= r["completed_ns"] <= end]
        peak = {k: max((sum(e[k] for e in sample.values()) for sample in good), default=None)
                for k in ("running", "waiting")}
        peak["total"] = max((sum(e["running"] + e["waiting"] for e in sample.values()) for sample in good), default=None)
        summary[role] = dict(in_request_window=len(good), sample_errors=sum("error" in r for r in rows),
                             engine_ids=sorted({engine for sample in good for engine in sample}), peak=peak)
    return summary


def send_requests(fixtures, bodies, router, run_id, output, deadline_ns, urls=(None, None)):
    output.mkdir(parents=True, exist_ok=False)
    barrier = threading.Barrier(len(bodies))
    token = os.environ.get("VLLM_API_KEY")
    stop = threading.Event()
    with ThreadPoolExecutor(max_workers=len(bodies) + sum(url is not None for url in urls)) as pool:
        observers = [pool.submit(observe_scheduler, url, stop, output / f"scheduler-{role}.jsonl")
                     for role, url in zip(("P", "D"), urls, strict=True) if url]
        try:
            results = list(pool.map(
                lambda job: submit(job, url=router.rstrip("/") + "/v1/completions", run=run_id, token=token,
                                   deadline_ns=deadline_ns, barrier=barrier, output=output),
                enumerate(zip(fixtures, bodies, strict=True))))
        finally:
            stop.set()
        for observer in observers:
            observer.result()
    with (output / "requests.json").open("x", encoding="utf-8") as stream:
        json.dump(results, stream, indent=2)
    summary = None
    if all(urls):
        summary = scheduler_summary(output, ("P", "D"), results)
        with (output / "scheduler-summary.json").open("x", encoding="utf-8") as stream:
            json.dump(summary, stream, indent=2)
    return results, summary


def probe_concurrency(router, route, body, run_id, output, deadline_ns, caps, model_len):
    # 首个 token 逐请求区分，避免让同一前缀的复用替代在途负载。
    original = body["prompt"]
    if len(original) != 560 or caps != {"P": 256, "D": 512}:
        raise ValueError("expected the frozen single-DP 560-token concurrency probe")
    cohort = [dict(input_tokens=[256 + index, *original[1:]], max_tokens=32,
                   expected_completion_tokens=32, finish_reason="length") for index in range(caps["D"])]
    requests = payloads(cohort, route["served_model_name"], model_len, "concurrency")
    results, summary = send_requests(cohort, requests, router, run_id, output, deadline_ns,
                                     (route["prefill"], route["decode"]))
    completed = sum(row["correct"] for row in results)
    observed = {role: row["peak"]["running"] for role, row in summary.items()}
    bounded = all(observed[role] is not None and 0 < observed[role] <= caps[role] for role in caps)
    receipt = dict(configured_caps=caps, requested=len(cohort), verified_response_shapes=completed,
                   prompt_template=original, first_token_range=[256, 256 + len(cohort) - 1], output_tokens=32,
                   peak_running=observed, observed_at_cap={role: observed[role] == cap for role, cap in caps.items()},
                   passed=completed == len(cohort) and bounded)
    with (output / "concurrency.json").open("x", encoding="utf-8") as stream:
        json.dump(receipt, stream, indent=2)
    if not receipt["passed"]:
        raise ValueError("concurrency probe lacked successful responses or bounded P/D scheduler evidence")


def main():
    cli = ArgumentParser(description=__doc__)
    cli.add_argument("fixtures", type=Path, help="JSON list of exact tokenized prompts and expected outputs")
    cli.add_argument("--mode", required=True, choices=("long", "host", "concurrency"))
    cli.add_argument("--router", required=True)
    cli.add_argument("--served-model", required=True)
    cli.add_argument("--model-len", required=True, type=int)
    cli.add_argument("--run-id", required=True)
    cli.add_argument("--output", required=True, type=Path)
    cli.add_argument("--timeout", type=int, default=300)
    cli.add_argument("--prefill-metrics", help="Prefill base URL for concurrent scheduler sampling")
    cli.add_argument("--decode-metrics", help="Decode base URL for concurrent scheduler sampling")
    cli.add_argument("--send", action="store_true", help="actually send requests, only after GPU handoff")
    args = cli.parse_args()
    if not re.fullmatch(r"[A-Za-z0-9_.-]{1,80}", args.run_id) or args.timeout <= 0:
        raise ValueError("invalid request ID or timeout")
    fixtures = read(args.fixtures)
    data = payloads(fixtures, args.served_model, args.model_len, args.mode)
    if len(data) > 512 or (args.mode != "concurrency" and len(data) != 1):
        raise ValueError("use one fixture for long/Host KV, at most 512 fixtures for concurrent probes")
    urls = (args.prefill_metrics, args.decode_metrics)
    if any(urls) and (not all(urls) or args.mode != "concurrency"):
        raise ValueError("set both P and D metric endpoints for a concurrency probe")
    if not args.send:
        print(json.dumps(dict(prepared=len(data), prompt_tokens=[len(r["prompt"]) for r in data],
                              mode=args.mode, sent=0)))
        return
    deadline_ns = monotonic_ns() + args.timeout * 10**9
    results, _ = send_requests(fixtures, data, args.router, args.run_id, args.output, deadline_ns, urls)
    if not all(result["correct"] for result in results):
        raise SystemExit(1)


if __name__ == "__main__":
    main()

