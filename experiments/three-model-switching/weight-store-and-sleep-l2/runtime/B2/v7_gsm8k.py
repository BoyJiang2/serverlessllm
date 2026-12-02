"""Check scoreable count and a frozen same-model GSM8K threshold independently."""

from argparse import ArgumentParser
from hashlib import sha256
from importlib.util import module_from_spec, spec_from_file_location
import json
from pathlib import Path

FIXTURE_SHA256 = "310171c8025dc59f0b1f4551ba5854e27f336b34efa2bb96e159855afba9cb98"


def suite_location(run, model):
    if model not in {"K", "G", "D"}:
        raise ValueError("unknown GSM8K model")
    return run / "gsm8k" / model, f"{run.name}-gsm8k-{model.lower()}"


def qualification(result, fixture, *, model, threshold_model, minimum_correct, reference=None):
    if model not in {"K", "G", "D"} or threshold_model != model:
        raise ValueError("the reference threshold must be for the same model")
    if type(minimum_correct) is not int or not 0 <= minimum_correct <= 50:
        raise ValueError("freeze a numeric threshold before the run")
    rows = result["rows"]
    if result["total"] != 50 or len(rows) != 50 or len(fixture["rows"]) != 50:
        raise ValueError("fixed 50-row GSM8K coverage is required")
    scoreable = 0
    correct = 0
    bad = []
    for row, original in zip(rows, fixture["rows"], strict=True):
        if (row["row"], row["row_sha256"]) != (original["row"], original["row_sha256"]):
            raise ValueError("GSM8K used a different row or order")
        if row["reason"] in {"match", "mismatch"} and row["extracted_number"] is not None:
            scoreable += 1
        else:
            bad.append(row["row"])
        if row["correct"] is True:
            if row["reason"] != "match":
                raise ValueError("declared correct without the frozen gold-match outcome")
            correct += 1
    if correct != result["correct"]:
        raise ValueError("GSM8K run aggregate differs from per-row evidence")
    verdict = dict(model=model, scoreable=scoreable, correct=correct, eligible=scoreable == 50,
                   minimum_correct=minimum_correct, passed=scoreable == 50 and correct >= minimum_correct,
                   unscoreable_rows=bad)
    if reference is None or not verdict["eligible"]:
        return verdict

    expected_model = {"K": "Kimi-K2.6", "G": "GLM-5.3", "D": "DeepSeek-V4-Pro"}[model]
    if (reference["model"] != expected_model or reference["fixture_sha256"] != FIXTURE_SHA256
            or reference["archive_complete"] is not True or reference["scoreable"] != 50):
        raise ValueError("invalid same-model fixed50 reference archive")
    categories = {
        (True, True): "both_correct", (True, False): "reference_only",
        (False, True): "candidate_only", (False, False): "both_wrong",
    }
    matched = dict.fromkeys(categories.values(), 0)
    for actual, native in zip(rows, reference["rows"], strict=True):
        if (native["question_id"] != f"test-{actual['row']:04d}"
                or native["reason"] not in ("match", "mismatch")
                or native["correct"] is not (native["reason"] == "match")):
            raise ValueError("reference question or score differs from the frozen pair")
        matched[categories[native["correct"], actual["correct"] is True]] += 1
    if matched["both_correct"] + matched["reference_only"] != reference["correct"]:
        raise ValueError("reference summary differs from the paired scores")
    verdict["paired"] = dict(reference_run=reference["reference_run"],
                             reference_capture_sha256=reference["capture_sha256"], **matched)
    return verdict


def fixed50_request(scorer, fixture, question, served_model, max_tokens=None):
    request = scorer.request_for(fixture, question, served_model)
    if max_tokens is not None:
        if type(max_tokens) is not int or max_tokens not in (4096, 8192):
            raise ValueError("unexpected fixed50 output token budget")
        request["max_tokens"] = max_tokens
    return request


def recompute_archive(run, scorer, reference, *, model, minimum_correct, max_tokens=None):
    if sha256(scorer.MANIFEST.read_bytes()).hexdigest() != FIXTURE_SHA256:
        raise ValueError("fixed50 manifest hash differs from the approved fixture")
    fixture = scorer.load_fixture()
    route_file = run / "route-table.json"
    route_bytes = route_file.read_bytes()
    served_model = json.loads(route_bytes)[model]["served_model_name"]
    archive, prefix = suite_location(run, model)
    legacy = run / "gsm8k"
    if model == "G" and not archive.exists() and (legacy / "result.json").is_file():
        archive, prefix = legacy, f"{run.name}-gsm8k"
    rows = []
    sources = {}
    for question in fixture["rows"]:
        index = question["row"]
        request_id = f"{prefix}-{index:02d}"
        request_path = archive / f"{index:02d}-request.json"
        response_path = archive / f"{index:02d}-response.json"
        request_raw = request_path.read_bytes()
        response_raw = response_path.read_bytes()
        if json.loads(request_raw) != fixed50_request(scorer, fixture, question, served_model, max_tokens):
            raise ValueError(f"stored request differs from the frozen template at row {index}")
        response = json.loads(response_raw)
        if ("http_status" not in response
                and (response.get("id") != f"chatcmpl-{request_id}" or response.get("model") != served_model)):
            raise ValueError(f"stored response belongs to a different request or model at row {index}")
        rows.append(dict(row=index, row_sha256=question["row_sha256"], request_id=request_id,
                         **scorer.score(response, question)))
        sources[request_path.name] = sha256(request_raw).hexdigest()
        sources[response_path.name] = sha256(response_raw).hexdigest()
    result = dict(rows=rows, total=len(rows), correct=sum(row["correct"] for row in rows))
    recorded = (archive / "result.json").read_bytes()
    if json.loads(recorded) != result:
        raise ValueError("stored fixed50 score does not match the original requests and responses")
    verdict = qualification(result, fixture, model=model, threshold_model=model,
                            minimum_correct=minimum_correct, reference=reference)
    if max_tokens is not None:
        verdict["request_max_tokens"] = max_tokens
    return dict(run_id=run.name, served_model=served_model, fixture_sha256=FIXTURE_SHA256,
                archived_result_sha256=sha256(recorded).hexdigest(), route_sha256=sha256(route_bytes).hexdigest(),
                raw_sha256=sources, **verdict)


def main():
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("run", type=Path)
    parser.add_argument("scorer", type=Path)
    parser.add_argument("--model", choices=("K", "G", "D"), required=True)
    parser.add_argument("--reference", type=Path, required=True)
    parser.add_argument("--reference-sha256", required=True)
    parser.add_argument("--minimum-correct", type=int, required=True)
    parser.add_argument("--max-tokens", type=int, choices=(4096, 8192))
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    raw = args.reference.read_bytes()
    if sha256(raw).hexdigest() != args.reference_sha256:
        raise ValueError("reference receipt hash differs from the comparison pin")
    spec = spec_from_file_location("fixed_gsm8k", args.scorer)
    scorer = module_from_spec(spec)
    spec.loader.exec_module(scorer)
    verdict = recompute_archive(args.run, scorer, json.loads(raw)[args.model],
                                model=args.model, minimum_correct=args.minimum_correct, max_tokens=args.max_tokens)
    with args.output.open("x", encoding="utf-8") as stream:
        json.dump(verdict, stream, indent=2)
        stream.write("\n")
    print(json.dumps({key: verdict[key] for key in ("run_id", "scoreable", "correct", "passed")}))
    if not verdict["passed"]:
        raise SystemExit(1)


if __name__ == "__main__":
    main()

