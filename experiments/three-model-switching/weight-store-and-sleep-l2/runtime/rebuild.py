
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


def digest_file(path):
    sha = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(8 * 1024 * 1024), b""):
            sha.update(block)
    return sha.hexdigest()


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
    if digest_file(path) != expected_sha:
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


def restore_software(bundle, expected, out, binding_template=None):
    kinds = ("runtime-dependencies", "software-overlays")
    for kind in kinds:
        archive = bundle / f"{kind}.tar.zst"
        if digest_file(archive) != expected[kind]:
            raise ValueError(f"dependency archive digest differs: {kind}")
    out.mkdir(parents=True, exist_ok=False)
    bindings = {} if binding_template is None else read(binding_template)
    restored = {}
    roles = set()
    for kind in kinds:
        root = (out / kind).resolve()
        root.mkdir()
        subprocess.run(["tar", "--zstd", "--no-same-owner", "--keep-old-files", "-xf",
                        str((bundle / f"{kind}.tar.zst").resolve()), "-C", str(root)], check=True)
        index = read(root / "DEPENDENCIES.json")
        roles.add(index["role"])
        for entry in index["dependencies"]:
            source = (root / relative_path(entry["archive_member"])).resolve(strict=True)
            if not source.is_relative_to(root):
                raise ValueError("software archive points outside its restored root")
            for original in entry["planned_sources"]:
                previous = restored.setdefault(original, str(source))
                if previous != str(source):
                    raise ValueError("conflicting software mounts for an archived source")
                key = "HOST_" + digest(original.encode())[:12].upper()
                if binding_template is None or key in bindings:
                    bindings[key] = str(source)
    if len(roles) != 1 or not roles <= {"P", "D"}:
        raise ValueError("dependency archives disagree about the P/D role")
    (out / "software-bindings.json").write_text(json.dumps(bindings, indent=2) + "\n", encoding="utf-8")
    print(f"Restored {len(restored)} software sources for {roles.pop()}.")


def cpu_import(plan_path, rendered_root, model, store, execute, host_libcuda=None):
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
        if host_libcuda is not None:
            driver = host_libcuda.resolve(strict=True)
            if (not driver.is_file() or not driver.name.startswith("libcuda.so.")
                    or any(ch in str(driver) for ch in ",\n")):
                raise ValueError("expected the host libcuda.so.1 or its versioned target")
            with driver.open("rb") as stream:
                if stream.read(4) != b"\x7fELF":
                    raise ValueError("host libcuda must be an ELF shared library")
            argv[2:2] = ["--mount", f"type=bind,src={driver},dst=/usr/lib/x86_64-linux-gnu/libcuda.so.1,readonly"]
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
    deps = commands.add_parser("restore-software")
    deps.add_argument("--bundle", type=Path, required=True)
    deps.add_argument("--sha256", type=Path, required=True, help="map archive stems to independently verified SHA-256")
    deps.add_argument("--out", type=Path, required=True)
    deps.add_argument("--binding-template", type=Path)
    check = commands.add_parser("cpu-import")
    check.add_argument("--plan", type=Path, required=True)
    check.add_argument("--runtime-root", type=Path, required=True)
    check.add_argument("--model", choices=("K", "G", "D"), required=True)
    check.add_argument("--store", action="store_true")
    check.add_argument("--execute", action="store_true")
    check.add_argument("--host-libcuda", type=Path, help="read-only host CUDA userspace library, with no devices")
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
    elif args.task == "restore-software":
        restore_software(args.bundle, read(args.sha256), args.out, args.binding_template)
    else:
        cpu_import(args.plan, args.runtime_root, args.model, args.store, args.execute, args.host_libcuda)


if __name__ == "__main__":
    main()

