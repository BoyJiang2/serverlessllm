
"""Verify the published v7 bundle or render one historical role plan locally."""
import argparse
from collections import Counter
import csv
import hashlib
import json
import os
from pathlib import Path
import re

ROOT = Path(__file__).resolve().parent
if os.name == "nt":
    ROOT = Path("\\\\?\\" + str(ROOT))
BASELINE = ROOT.parent
EXTREME = BASELINE.with_name("memory-pool-ablation")
REPOSITORY = ROOT.parents[3]
SLOT = re.compile(r"@@([A-Z0-9_]+)@@")


def read(path):
    return json.loads(path.read_text(encoding="utf-8"))


def match_file(path, sha256, size=None):
    content = path.read_bytes()
    if hashlib.sha256(content).hexdigest() != sha256 or size is not None and len(content) != size:
        raise ValueError(f"artifact digest or size mismatch: {path}")


def verify(manifest):
    for name, artifact in manifest["derived_artifacts"].items():
        match_file(BASELINE / name, artifact["sha256"], artifact["bytes"])
    index = read(BASELINE / "evidence-index.json")
    if index["derived_artifacts"] != manifest["derived_artifacts"]:
        raise ValueError("report index differs from the reproduction manifest")
    for name, receipt in index.get("public_projection", {}).get("receipts", {}).items():
        published = receipt["published"]
        match_file(BASELINE / name, published["sha256"], published["bytes"])
    identities = set()
    for entry in manifest["plans"]:
        path = ROOT / entry["path"]
        match_file(path, entry["published_sha256"])
        plan = read(path)
        keys = ("baseline", "sequence", "role", "run_id")
        if any(plan[key] != entry[key] for key in keys):
            raise ValueError(f"wrong plan identity: {path}")
        if len(plan["steps"]) != 7 or plan["host_kv_gib"] != manifest["host_kv_gib"][plan["role"]]:
            raise ValueError(f"wrong steps or Host KV allocation: {path}")
        store = manifest[f'{plan["baseline"].lower()}_weight_store_gib'][plan["role"]]
        if plan["weight_store_gib"] != store:
            raise ValueError(f"wrong Store allocation: {path}")
        identities.add(tuple(plan[key] for key in keys[:3]))
    if len(identities) != 12 or len(manifest["plans"]) != 12:
        raise ValueError("expected six rounds with exactly two role plans each")
    for artifact in manifest["source_candidates"]:
        if artifact["status"] == "published":
            match_file(ROOT / artifact["path"], artifact.get("published_sha256", artifact["source_sha256"]))
    for artifact in manifest.get("mounted_sources", []):
        source_root = REPOSITORY if artifact.get("repository_path") else ROOT
        match_file(source_root / artifact["path"], artifact["sha256"])
    with (BASELINE / "segments.csv").open(encoding="utf-8", newline="") as stream:
        rows = list(csv.DictReader(stream))
    counts = Counter((row["baseline"], row["sequence"]) for row in rows)
    if len(counts) != 6 or set(counts.values()) != {7} or len(rows) != 42:
        raise ValueError("expected 6 formal rounds and 42 segments")
    if len({(row["run_id"], row["segment"]) for row in rows}) != 42:
        raise ValueError("duplicate formal segments")

    groups = read(EXTREME / "status.json")["groups"]
    statuses = {g["group"]: g["status"] for g in groups}
    if statuses != {"01": "accepted", "02": "accepted", "03": "pending_acceptance",
                    "04": "protocol_only", "05": "protocol_only"}:
        raise ValueError("unexpected ablation inventory")
    for group in groups:
        if group["status"] != "accepted":
            continue
        path = EXTREME / group["file"]
        match_file(path, group["sha256"])
        receipt = read(path)
        if not (receipt["passed"] and receipt["run_id"] == group["run_id"]
                and len(receipt["segments"]) == 7 and receipt["release"]["passed"]
                and receipt["release"]["common_zero_seconds"] >= 60):
            raise ValueError(f"accepted tier has inconsistent evidence: {path}")
    print("Verified 12 role plans, 42 baseline segments, and 14 accepted ablation segments.")


def report_bindings(plan):
    return set(SLOT.findall(json.dumps(plan)))


def resolve(value, bindings):
    if isinstance(value, dict):
        return {resolve(key, bindings): resolve(item, bindings) for key, item in value.items()}
    if isinstance(value, list):
        return [resolve(item, bindings) for item in value]
    return SLOT.sub(lambda match: bindings[match[1]], value) if isinstance(value, str) else value


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("action", choices=["verify", "bindings", "materialize"])
    cli.add_argument("--baseline", choices=["B1", "B2"])
    cli.add_argument("--sequence", choices=["S1", "S2", "S3"])
    cli.add_argument("--role", choices=["P", "D"])
    cli.add_argument("--bindings", type=Path)
    cli.add_argument("--out", type=Path)
    args = cli.parse_args()
    manifest = read(ROOT / "manifest.json")
    if args.action == "verify":
        verify(manifest)
        return
    if not all((args.baseline, args.sequence, args.role)):
        cli.error("select --baseline, --sequence, and --role")
    path = ROOT / "plans" / args.baseline / args.sequence / f"{args.role}.json"
    entry = next(p for p in manifest["plans"] if ROOT / p["path"] == path)
    match_file(path, entry["published_sha256"])
    plan = read(path)
    required = report_bindings(plan)
    if args.action == "bindings":
        plan_bindings = {name: {"value": None, "hint": manifest["bindings"][name]}
                         for name in sorted(required)}
        print(json.dumps(plan_bindings, indent=2))
        return
    if args.bindings is None or args.out is None:
        cli.error("materialize requires --bindings and --out")
    supplied = read(args.bindings)
    bindings = {key: item.get("value") if isinstance(item, dict) else item
                for key, item in supplied.items()}
    missing = sorted(key for key in required if not isinstance(bindings.get(key), str)
                     or not bindings[key] or SLOT.search(bindings[key]))
    if missing:
        cli.error(f"missing concrete bindings: {', '.join(missing)}")
    with args.out.open("x", encoding="utf-8", newline="\n") as stream:
        json.dump(resolve(plan, bindings), stream, indent=2)
        stream.write("\n")


if __name__ == "__main__":
    main()
