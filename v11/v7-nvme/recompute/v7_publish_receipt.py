"""Record a verified, fixed GitHub publication for the v7 813 GiB first batch."""
import argparse
from hashlib import sha256
import json
from pathlib import Path, PurePosixPath
import re
import subprocess


REPO = "BoyJiang2/serverlessllm"
REMOTE = f"https://github.com/{REPO}.git"
REPORTS = PurePosixPath("/data/brick2/boyjiang/pd-1p1d-baselines/reports")
INDEX = "evidence-index.json"
ARTIFACTS = {"FINAL-1P1D-S1S2S3-SUMMARY.md", "segments.csv", "b1-b2-switch-sequences.png"}
S1_ARTIFACTS = {"FINAL-1P1D-S1-SUMMARY.md", "segments.csv", "b1-b2-switch-sequences.png"}
NVME_ARTIFACTS = ARTIFACTS | {"paired-comparisons.csv", "pre-launch-standby.csv", "recovery-breakdown.csv"}


def verify_publication(commit, index_path, server_index, read_blob):
    if not re.fullmatch(r"[a-f0-9]{40}", commit):
        raise ValueError("publication must use a full GitHub commit SHA")
    if not server_index.is_relative_to(REPORTS) or ".." in server_index.parts or server_index.name != INDEX:
        raise ValueError("expected the archived Prefill evidence index")
    raw = read_blob(index_path)
    evidence = json.loads(raw)
    scope = evidence.get("scope")
    nvme = scope == "nvme-series"
    segments, artifacts = (7, S1_ARTIFACTS) if scope == "s1-first" else (21, ARTIFACTS)
    if nvme:
        artifacts = NVME_ARTIFACTS
    schema = "1p1d-v7-nvme-series" if nvme else "1p1d-v7-first-batch"
    if (evidence["schema"] != schema or evidence["passed"] is not True
            or scope not in (None, "s1-first", "direct-series", "nvme-series")
            or evidence["host_kv_capacity_gib"] != 813 or evidence["observations_per_position"] != 1
            or evidence["formal_segments_per_baseline"] != segments or set(evidence["formal_receipts"]) != {"B1", "B2"}
            or set(evidence["derived_artifacts"]) != artifacts):
        raise ValueError("GitHub index must describe the accepted 813 GiB first batch with its chart")
    for name, expected in evidence["derived_artifacts"].items():
        data = read_blob(index_path.with_name(name))
        if len(data) != expected["bytes"] or sha256(data).hexdigest() != expected["sha256"]:
            raise ValueError(f"GitHub artifact differs from the published index: {name}")
    protocol = {"s1-first": "v7-813-s1-publication", "nvme-series": "v7-813-nvme-series-publication"}.get(
        scope, "v7-813-first-batch-publication")
    return dict(protocol=protocol, repo=REPO, commit=commit,
                evidence_index=dict(path=str(server_index), sha256=sha256(raw).hexdigest()))


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--repo", type=Path, required=True, help="local Git repository with the published commit")
    cli.add_argument("--branch", required=True, help="GitHub branch that currently points to the published commit")
    cli.add_argument("--commit", required=True, help="full SHA returned by publication")
    cli.add_argument("--index", type=PurePosixPath, required=True, help="repository-relative evidence-index.json")
    cli.add_argument("--server-index", type=PurePosixPath, required=True, help="identical Prefill evidence-index.json")
    cli.add_argument("--out", type=Path, required=True, help="new local first-batch-publication.json")
    args = cli.parse_args()
    if args.index.is_absolute() or ".." in args.index.parts or args.index.name != INDEX:
        cli.error("--index must be a repository-relative evidence-index.json")
    if args.out.exists():
        cli.error("--out already exists")

    def git(*command):
        return subprocess.check_output(["git", "-C", args.repo, *command], timeout=60)

    ref = f"refs/heads/{args.branch}"
    observed = git("ls-remote", "--exit-code", "--refs", REMOTE, ref).decode().splitlines()
    if observed != [f"{args.commit}\t{ref}"]:
        raise ValueError("GitHub branch does not point to the expected fixed publication")
    receipt = verify_publication(args.commit, args.index, args.server_index,
                                 lambda path: git("show", f"{args.commit}:{path}"))
    with args.out.open("x", encoding="utf-8") as stream:
        json.dump(receipt, stream, indent=2)
        stream.write("\n")


if __name__ == "__main__":
    main()
