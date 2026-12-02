
"""Stage the archived two-host runtime and verify external GPU replay inputs."""
import argparse
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import subprocess
import sys
import tarfile
from tempfile import TemporaryDirectory

RUNTIME = Path(__file__).resolve().parent
if os.name == "nt":
    RUNTIME = Path("\\\\?\\" + str(RUNTIME))
REPOSITORY = RUNTIME.parents[3]
BUNDLE = RUNTIME.parent / "reproduce"
TOKEN = re.compile(r"@@([A-Z0-9_]+)@@")
SHA = re.compile(r"[0-9a-f]{64}")
SAFE_BINDING = re.compile(r"[A-Za-z0-9/_.:\-]+")
MIXED_SOURCE = "lmcache/mixed_glm51.py"
MIXED_ORIGINAL = "881b88fdfc888adf12aa4cd404c76b65af5885b793891bffe247ca8c18f0d132"


def read(path):
    return json.loads(path.read_bytes())


def digest(data):
    return hashlib.sha256(data).hexdigest()


def relative_path(name):
    path = PurePosixPath(name)
    if path.is_absolute() or ".." in path.parts or "\\" in name:
        raise ValueError(f"unsafe manifest path: {name}")
    return path


def sources():
    files = {}
    for item in read(RUNTIME / "source-index.json")["files"]:
        name = relative_path(item["path"])
        external = item.get("repository_source")
        source = REPOSITORY / relative_path(external) if external else RUNTIME / name
        data = source.read_bytes()
        if digest(data) != item["published_sha256"]:
            raise ValueError(f"source digest differs: {name}")
        if name in files:
            raise ValueError(f"duplicate runtime source: {name}")
        files[name] = data
    return files


def stage(files, bindings, out):
    required = set().union(*(set(TOKEN.findall(data.decode("utf-8"))) for data in files.values()))
    missing = [name for name in sorted(required) if name not in bindings]
    if missing:
        raise ValueError(f"provide bindings: {', '.join(missing)}")
    for name in required:
        value = bindings[name]
        if not isinstance(value, str) or value and not SAFE_BINDING.fullmatch(value):
            raise ValueError(f"invalid layout binding: {name}")
    rendered = {name: TOKEN.sub(lambda m: bindings[m[1]], data.decode("utf-8"))
                for name, data in files.items()}
    mixed = digest(rendered[PurePosixPath(MIXED_SOURCE)].encode())
    for baseline in ("B1", "B2"):
        launcher = PurePosixPath(baseline, "phase1b_lmcache.py")
        rendered[launcher] = rendered[launcher].replace(MIXED_ORIGINAL, mixed)
    for name, text in rendered.items():
        if name.suffix == ".py":
            compile(text, str(name), "exec")
        if name.suffix == ".json":
            json.loads(text)
    out.mkdir(parents=True, exist_ok=False)
    for name, text in rendered.items():
        dst = out / name
        dst.parent.mkdir(parents=True, exist_ok=True)
        dst.write_bytes(text.encode())
    print(f"Staged {len(rendered)} hash-verified files. No services launched.")


def verify_image(path, image_id, expected_sha):
    if not SHA.fullmatch(expected_sha):
        raise ValueError(f"missing approved archive SHA-256 for {image_id}")
    with path.open("rb") as stream:
        if hashlib.file_digest(stream, "sha256").hexdigest() != expected_sha:
            raise ValueError(f"image archive hash differs for {image_id}")
    with tarfile.open(path, "r:*") as archive:
        manifest = archive.extractfile("manifest.json")
        if manifest is None:
            raise ValueError(f"expected docker save archive: {path}")
        for image in json.load(manifest):
            config = archive.extractfile(image["Config"])
            if config and "sha256:" + digest(config.read()) == image_id:
                return
    raise ValueError(f"archive cannot provide the pinned Docker config ID {image_id}")


def verify_checkpoint(spec):
    root = Path(spec["checkpoint"])
    expected = spec["checkpoint_identity"]
    for name, sha in expected["metadata_sha256"].items():
        if digest((root / relative_path(name)).read_bytes()) != sha:
            raise ValueError(f"checkpoint metadata hash differs: {root / name}")
    index = read(root / "model.safetensors.index.json")
    names = sorted(set(index["weight_map"].values()))
    sizes = [(name, (root / relative_path(name)).stat().st_size) for name in names]
    if (len(sizes) != expected["shard_count"]
            or sum(size for _, size in sizes) != expected["shard_bytes"]
            or digest(json.dumps(sizes).encode()) != expected["relative_shard_sizes_sha256"]):
        raise ValueError(f"checkpoint shard identity differs: {root}")


def verify_inputs(plan_path, artifacts, load_images):
    plan = read(plan_path)
    if TOKEN.search(json.dumps(plan)):
        raise ValueError("materialize the role plan before checking deployment inputs")
    all_workers = [*plan["workers"].values(), *plan.get("store_workers", {}).values()]
    sidecar = plan.get("store_sidecar") or {}
    store = [sidecar] if sidecar.get("image_id") else []
    image_ids = {entry["image_id"] for entry in all_workers + store}
    loaded_archives = []
    for image_id in sorted(image_ids):
        expected = artifacts["images"][image_id]
        path = Path(expected["archive"])
        verify_image(path, image_id, expected["sha256"])
        loaded_archives.append((image_id, path))
    first_loads = {step["model"] for step in plan["steps"] if step["action"] == "load_safetensors_cold"}
    active_workers = [plan["workers"][model] for model in sorted(first_loads)]
    for worker in active_workers:
        verify_checkpoint(worker)
    mount_sources = {m["source"] for spec in active_workers + list(plan.get("store_workers", {}).values()) + store
                     for m in spec.get("mounts_ro", [])}
    unavailable = sorted(path for path in mount_sources if not Path(path).exists())
    if unavailable:
        raise ValueError(f"missing mounts: {unavailable}")
    if load_images:
        for image_id, path in loaded_archives:
            subprocess.run(["docker", "load", "--input", str(path)], check=True)
            observed = subprocess.check_output(["docker", "image", "inspect",
                                                "--format", "{{.Id}}", image_id], text=True).strip()
            if observed != image_id:
                raise ValueError(f"Docker read-back differs for {image_id}")
    print(f"Verified {plan['role']} image archives and available input mounts. GPU runtime has not been exercised.")


def cpu_import(plan_path, rendered_root, model, store, execute):
    plan = read(plan_path)
    if TOKEN.search(json.dumps(plan)):
        raise ValueError("materialize the role plan before rendering the CPU import")
    spec = plan["store_workers" if store else "workers"][model]
    launcher = rendered_root / "v6_worker_command.py"
    with TemporaryDirectory() as directory:
        worker = Path(directory) / "worker.json"
        worker.write_text(json.dumps(spec), encoding="utf-8")
        argv = json.loads(subprocess.check_output([sys.executable, "-B", str(launcher), str(worker)]))
        if ("--gpus" in argv or "--device" in argv or "--check" not in argv
                or argv[argv.index("--network") + 1] != "none"
                or argv[argv.index("--runtime") + 1] != "runc"
                or "NVIDIA_VISIBLE_DEVICES=void" not in argv or "CUDA_VISIBLE_DEVICES=" not in argv):
            raise ValueError("CPU import command would not use the expected device-hidden isolation")
        if execute:
            subprocess.run(argv, check=True)
        else:
            print(json.dumps({"argv": argv, "worker": spec, "ephemeral_worker_file": str(worker)}, indent=2))


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    commands = cli.add_subparsers(dest="task", required=True)
    commands.add_parser("verify-sources")
    commands.add_parser("bindings")
    render = commands.add_parser("stage")
    render.add_argument("--layout", type=Path, required=True)
    render.add_argument("--out", type=Path, required=True)
    verify = commands.add_parser("check-inputs")
    verify.add_argument("--plan", type=Path, required=True)
    verify.add_argument("--artifacts", type=Path, required=True)
    verify.add_argument("--load-images", action="store_true")
    check = commands.add_parser("cpu-import")
    check.add_argument("--plan", type=Path, required=True)
    check.add_argument("--runtime-root", type=Path, required=True)
    check.add_argument("--model", choices=("K", "G", "D"), required=True)
    check.add_argument("--store", action="store_true")
    check.add_argument("--execute", action="store_true")
    args = cli.parse_args()
    if args.task == "verify-sources":
        print(f"Verified {len(sources())} runtime source files.")
    elif args.task == "bindings":
        keys = sorted(set().union(*(set(TOKEN.findall(data.decode("utf-8"))) for data in sources().values())))
        print(json.dumps(dict.fromkeys(keys), indent=2))
    elif args.task == "stage":
        stage(sources(), read(args.layout), args.out)
    elif args.task == "check-inputs":
        verify_inputs(args.plan, read(args.artifacts), args.load_images)
    else:
        cpu_import(args.plan, args.runtime_root, args.model, args.store, args.execute)


if __name__ == "__main__":
    main()

