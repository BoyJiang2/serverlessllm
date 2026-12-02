"""Read the frozen PD GSM8K subset and score completed chat responses."""

import hashlib
import json
import re
from decimal import Decimal
from pathlib import Path


MANIFEST = Path(__file__).with_name("manifest.json")
NUMBER = r"[+-]?(?:[0-9]+|[0-9]{1,3}(?:,[0-9]{3})+)(?:\.[0-9]+)?"
FINAL_ANSWER = re.compile(rf"####[ \t]+({NUMBER})")


def final_number(text):
    if not isinstance(text, str):
        return None
    match = FINAL_ANSWER.fullmatch(text.rstrip().rsplit("\n", 1)[-1].strip())
    return Decimal(match[1].replace(",", "")) if match else None


def row_hash(question, answer):
    pair = json.dumps([question, answer], ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(pair.encode("utf-8")).hexdigest()


def load_fixture():
    fixture = json.loads(MANIFEST.read_text(encoding="utf-8"))
    rows = fixture["rows"]
    if [row["row"] for row in rows] != list(range(50)):
        raise ValueError("Frozen row selection or order changed")
    if hashlib.sha256(Path(__file__).read_bytes()).hexdigest() != fixture["scoring"]["sha256"]:
        raise ValueError("Frozen scoring code hash changed")
    for row in rows:
        answer = final_number(row["answer"])
        if (answer is None or format(answer, "f") != row["expected_number"]
                or row_hash(row["question"], row["answer"]) != row["row_sha256"]):
            raise ValueError(f"Frozen question or reference changed at row {row['row']}")
    return fixture


def request_for(fixture, row, model):
    prompt = fixture["request"]["prompt_template"].format(question=row["question"])
    return dict(fixture["request"]["parameters"], model=model,
                messages=[{"role": "user", "content": prompt}])


def score(response, row):
    try:
        choice = response["choices"][0]
        finish_reason = choice["finish_reason"]
        content = choice["message"]["content"]
    except (KeyError, IndexError, TypeError):
        return {"correct": False, "reason": "malformed_chat_response", "extracted_number": None}
    number = final_number(content)
    correct = finish_reason == "stop" and number is not None and number == Decimal(row["expected_number"])
    reason = "match" if correct else "mismatch"
    if finish_reason != "stop":
        reason = "incomplete_response"
    elif number is None:
        reason = "missing_final_number"
    return {"correct": correct, "reason": reason,
            "extracted_number": format(number, "f") if number is not None else None}


if __name__ == "__main__":
    fixture = load_fixture()
    for row in fixture["rows"]:
        body = request_for(fixture, row, "cpu-check")
        assert body["temperature"] == 0 and body["max_tokens"] == 4096 and not body["stream"]
        assert row["question"] in body["messages"][0]["content"]
        response = {"choices": [{"finish_reason": "stop", "message": {"content": row["answer"]}}]}
        assert score(response, row)["correct"]
    row = {"expected_number": "-1234.50"}
    response = {"choices": [{"finish_reason": "stop", "message": {"content": "Reasoning\n#### -1,234.500\n"}}]}
    assert score(response, row)["correct"]
    response["choices"][0]["finish_reason"] = "length"
    assert score(response, row)["reason"] == "incomplete_response"
    for text in ("reasoning 18", "#### -1,234.50\ntrailing text", "#### 12,34", "#### 18 x"):
        assert final_number(text) is None
    assert score({}, row)["reason"] == "malformed_chat_response"
    assert not score({"choices": [{"finish_reason": "stop", "message": {"content": "#### 24"}}]}, row)["correct"]
    print("GSM8K fixture OK: 50/50 reference answers and malformed, truncated and wrong-answer checks")
