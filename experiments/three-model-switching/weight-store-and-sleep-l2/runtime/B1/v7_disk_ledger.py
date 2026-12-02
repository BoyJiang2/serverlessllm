"""Inventory the exact image, Store and JIT paths in plans on their owning host."""

from argparse import ArgumentParser
from hashlib import sha256
import json
import mmap
import os
from pathlib import Path
import socket
import stat
import subprocess
from tempfile import TemporaryDirectory
import time

ROLES = {"@@P_HOST@@": "P", "@@P_HOST@@": "P", "@@D_HOST@@": "D", "@@D_HOST@@": "D"}
NVME_MIN_FREE = 50 << 30
DECODE_V4_STORE = "@@VOLUME_3@@@@ACCOUNT_SUFFIX@@/pd-1p1d-baselines/v4-store-conversion-20261107T020633Z"


def nvme_paths(plan):
    """Select the weight inputs that this sequence will actually load."""
    paths = {}
    for step in plan["steps"]:
        code = step["model"]
        if step["action"] == "start_store_new_worker":
            worker = plan["store_workers"][code]
            artifact = worker["store_artifact"]
            source, target = artifact["path"], artifact["logical"]
            kind = "store"
            sidecar = plan["store_sidecar"]
            if sidecar["artifacts"][code] != dict(source=source, container_path=target):
                raise ValueError(f"{code} Store worker and sidecar use different artifacts")
            check_weight_bind(sidecar, source, target)
            if plan["role"] == "D" and code == "D" and source != DECODE_V4_STORE:
                raise ValueError("Decode V4 does not use the fixed brick3 Store artifact")
        elif step["action"] in ("load_safetensors_cold", "wake_checkpoint_same_worker"):
            worker = plan["workers"][code]
            source, target = worker["checkpoint"], worker["engine"]["model"]
            kind = "checkpoint"
        else:
            raise ValueError(f"Unrecognized weight-loading action: {step['action']}")
        check_weight_bind(worker, source, target)
        paths.setdefault((kind, code, source, target), []).append(step["step"])
    return paths


def check_weight_bind(plan, source, target):
    bindings = [row["source"] for row in plan["mounts_ro"] if row["target"] == target]
    if bindings != [source]:
        raise ValueError(f"{target} bind differs from the selected weight source")


def require_nvme(path):
    row = medium(path)
    if row["filesystem"] != "xfs" or not row["backing"].startswith("/dev/nvme"):
        raise ValueError(f"Expected local XFS/NVMe for {path}: {row['backing']} {row['filesystem']}")
    return row


def checkpoint_shards(root):
    index = root / "model.safetensors.index.json"
    if index.exists():
        names = sorted(set(json.loads(index.read_bytes())["weight_map"].values()))
        if not names or any(Path(name).is_absolute() or ".." in Path(name).parts
                            or Path(name).suffix != ".safetensors" for name in names):
            raise ValueError(f"Invalid shard paths in {index}")
        return [root / name for name in names]
    return sorted(root.glob("*.safetensors"))


def nvme_preflight(raw):
    plan = json.loads(raw)
    role = ROLES[socket.gethostname().split(".")[0]]
    if role != plan["role"]:
        raise ValueError("NVMe preflight must run on the plan's owning host")
    groups = []
    mounts = set(("@@VOLUME_1@@", "@@VOLUME_2@@" if role == "P" else "@@VOLUME_3@@"))
    for (kind, code, source, target), steps in nvme_paths(plan).items():
        root = Path(source)
        mount = require_nvme(root)
        if kind == "checkpoint":
            files = checkpoint_shards(root)
        else:
            files = sorted(root.rglob("tensor.data_*"))
        if not files:
            raise ValueError(f"No {kind} weight files at {root}")
        shards = []
        for file in files:
            row = require_nvme(file)
            resolved = Path(row["resolved_path"])
            if not resolved.is_relative_to(mount["resolved_path"]) or not resolved.is_file():
                raise ValueError(f"Weight file escapes its container bind: {file}")
            mounts.add(row["mount"])
            shards.append(dict(path=str(file.relative_to(root)), realpath=str(resolved),
                               backing=row["backing"], filesystem=row["filesystem"],
                               bytes=resolved.stat().st_size))
        mounts.add(mount["mount"])
        groups.append(dict(kind=kind, model=code, mount=mount, container_target=target,
                           steps=steps, files=shards))
    space = {}
    for path in sorted(mounts):
        if role == "D" and path == "@@VOLUME_0@@":
            raise ValueError("Decode may not use brick0 for weight inputs")
        line = subprocess.check_output(["df", "-B1", "--output=avail", path], text=True, timeout=10)
        space[path] = int(line.splitlines()[-1])
        if space[path] < NVME_MIN_FREE:
            raise ValueError(f"Under 50 GiB available on {path}: {space[path]}")
    return dict(schema="v7-nvme-mount-preflight", passed=True, baseline=plan["baseline"],
                sequence=plan["sequence"], role=role, plan_sha256=sha256(raw).hexdigest(),
                matrix_sha256=plan["matrix_sha256"], checked_wall_ns=time.time_ns(),
                available_bytes=space, inputs=groups)


def direct_sha256(file, expected_size, buffer):
    """Read the full payload while leaving the cold-page admission independent."""
    digest = sha256()
    count = 0
    with open(file, "rb", opener=lambda name, flags: os.open(name, flags | os.O_DIRECT)) as src:
        before = os.fstat(src.fileno())
        while count < expected_size and (amount := os.readv(src.fileno(), [buffer])):
            digest.update(buffer[:amount])
            count += amount
        after = os.fstat(src.fileno())
    identity = lambda value: (value.st_dev, value.st_ino, value.st_size, value.st_mtime_ns, value.st_ctime_ns)
    if count != expected_size or identity(before) != identity(after) or identity(after) != identity(file.stat()):
        raise ValueError(f"Weight file changed or read was incomplete: {file}")
    return dict(bytes=count, sha256=digest.hexdigest(), device=after.st_dev, inode=after.st_ino,
                mtime_ns=after.st_mtime_ns, ctime_ns=after.st_ctime_ns)


def nvme_hashes(receipts):
    role = ROLES[socket.gethostname().split(".")[0]]
    groups = {}
    origins = []
    for receipt in receipts:
        raw = receipt.read_bytes()
        proof = json.loads(raw)
        if proof["role"] != role or proof["schema"] != "v7-nvme-mount-preflight" or proof["passed"] is not True:
            raise ValueError(f"Cannot hash inputs for a different role or invalid mount receipt: {receipt}")
        origins.append(dict(path=str(receipt), sha256=sha256(raw).hexdigest()))
        for group in proof["inputs"]:
            key = group["kind"], group["model"], group["mount"]["resolved_path"]
            if groups.setdefault(key, group["files"]) != group["files"]:
                raise ValueError(f"Mount receipts disagree on the weight files: {key}")
    rows = []
    with mmap.mmap(-1, 4 << 20) as buffer, memoryview(buffer) as view:
        for (kind, code, root), files in groups.items():
            items = {}
            for item in files:
                path = Path(root) / item["path"]
                if str(path.resolve(strict=True)) != item["realpath"]:
                    raise ValueError(f"Weight path changed after mount preflight: {path}")
                items[item["path"]] = direct_sha256(path, item["bytes"], view)
            rows.append(dict(kind=kind, model=code, root=root, files=items))
    return dict(schema="v7-nvme-weight-sha256", role=role, passed=True, mount_receipts=origins,
                checked_wall_ns=time.time_ns(), inputs=rows)


def verify_nvme_manifest(plan, runtime, mounts, weights):
    """Recheck the actual plan against the lock, mount and full-weight receipts."""
    raw = (runtime / "nvme-config-lock.json").read_bytes()
    lock = json.loads(raw)
    lock_sha = sha256(raw).hexdigest()
    if (lock["protocol"] != "v7-nvme-config-lock" or lock["baseline"] != plan["baseline"]
            or plan["matrix_sha256"] != lock["matrix_sha256"]
            or plan["worker_inputs_sha256"] != lock["worker_inputs_sha256"]):
        raise ValueError("Worker plan does not match the independent NVMe lock")
    mount_raw = mounts.read_bytes()
    mount = json.loads(mount_raw)
    weight = json.loads(weights.read_bytes())
    role = plan["role"]
    if (mount["schema"] != "v7-nvme-mount-preflight" or mount["passed"] is not True
            or mount["role"] != role or mount["baseline"] != plan["baseline"]
            or mount["sequence"] != plan["sequence"] or mount["lock_sha256"] != lock_sha
            or weight["schema"] != "v7-nvme-weight-sha256" or weight["passed"] is not True
            or weight["role"] != role
            or dict(path=str(mounts), sha256=sha256(mount_raw).hexdigest()) not in weight["mount_receipts"]):
        raise ValueError("Missing matching NVMe mount and weight receipts")
    actual = nvme_paths(plan)
    expected = {(item["kind"], item["model"], item["mount"]["path"], item["container_target"]): item["steps"]
                for item in mount["inputs"]}
    if actual != expected:
        raise ValueError("Actual weight inputs differ from the NVMe mount receipt")
    hashes = {(item["kind"], item["model"], item["root"]): item["files"] for item in weight["inputs"]}
    for group in mount["inputs"]:
        root = Path(group["mount"]["resolved_path"])
        if Path(group["mount"]["path"]).resolve(strict=True) != root:
            raise ValueError(f"Weight mount moved after preflight: {root}")
        files = hashes[(group["kind"], group["model"], str(root))]
        if set(files) != {row["path"] for row in group["files"]}:
            raise ValueError(f"SHA-256 receipt does not cover all files for {root}")
        for row in group["files"]:
            path = root / row["path"]
            file = files[row["path"]]
            data = path.stat()
            actual = data.st_dev, data.st_ino, data.st_size, data.st_mtime_ns, data.st_ctime_ns
            expected = tuple(file[key] for key in ("device", "inode", "bytes", "mtime_ns", "ctime_ns"))
            if actual != expected or str(path.resolve(strict=True)) != row["realpath"]:
                raise ValueError(f"Weight file changed after SHA-256 verification: {path}")
        require_nvme(root)
    for path in mount["available_bytes"]:
        line = subprocess.check_output(["df", "-B1", "--output=avail", path], text=True, timeout=10)
        if int(line.splitlines()[-1]) < NVME_MIN_FREE:
            raise ValueError(f"Under 50 GiB available on {path}")
    return dict(role=role, lock_sha256=lock_sha, plan_sha256=plan_identity(plan),
                mount_sha256=sha256(mount_raw).hexdigest(),
                weight_sha256=sha256(weights.read_bytes()).hexdigest())


def plan_identity(plan):
    return sha256(json.dumps(plan, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def verify_nvme_hash_pair(weights):
    copies = {}
    for role, path in weights.items():
        receipt = json.loads(Path(path).read_bytes())
        if receipt["role"] != role or receipt["schema"] != "v7-nvme-weight-sha256" or receipt["passed"] is not True:
            raise ValueError(f"Invalid {role} NVMe weight receipt")
        copies[role] = {(group["kind"], group["model"]): {name: (row["sha256"], row["bytes"])
                       for name, row in group["files"].items()} for group in receipt["inputs"]}
    if set(copies) != {"P", "D"} or not copies["P"] or copies["P"] != copies["D"]:
        raise ValueError("Local P/D weight copies differ in content or shard coverage")


def verify_nvme_launch(runtime, admission, plans):
    lock_sha = sha256((runtime / "nvme-config-lock.json").read_bytes()).hexdigest()
    record = admission["v7_nvme"]
    raw = Path(record["path"]).read_bytes()
    proof = json.loads(raw)
    p = plans["P"]
    if (sha256(raw).hexdigest() != record["sha256"] or record["lock_sha256"] != lock_sha
            or proof["schema"] != "v7-nvme-handoff" or proof["nodes"] != admission["nodes"]
            or (proof["run_id"], proof["baseline"], proof["sequence"]) != (p["run_id"], p["baseline"], p["sequence"])
            or proof["runtime_sha256"] != sha256((runtime / "SHA256SUMS").read_bytes()).hexdigest()):
        raise ValueError("NVMe admission or handoff changed after dispatch")
    for role, plan in plans.items():
        if proof["proofs"][role]["plan_sha256"] != plan_identity(plan):
            raise ValueError(f"{role} runtime plan changed after NVMe admission")


def medium(path):
    resolved = path.resolve(strict=True)
    item, = json.loads(subprocess.check_output(
        ["findmnt", "--json", "--target", str(resolved), "--output", "SOURCE,FSTYPE,TARGET"],
        timeout=10,
    ))["filesystems"]
    fs = resolved.stat().st_dev
    space = os.statvfs(resolved)
    return dict(path=str(path), resolved_path=str(resolved), device=fs,
                mount=item["target"], backing=item["source"], filesystem=item["fstype"],
                filesystem_capacity_bytes=space.f_blocks * space.f_frsize,
                filesystem_available_bytes=space.f_bavail * space.f_frsize)


def directory_footprint(path, counted):
    item = medium(path)
    files = 0
    logical = allocated = unique_allocated = 0
    links = []
    for parent, dirs, names in os.walk(path, followlinks=False):
        for name in dirs:
            child = Path(parent) / name
            if child.is_symlink():
                links.append(str(child.relative_to(path)))
        for name in names:
            child = Path(parent) / name
            if child.is_symlink():
                links.append(str(child.relative_to(path)))
                continue
            data = child.stat()
            if not stat.S_ISREG(data.st_mode):
                continue
            if data.st_dev != item["device"]:
                raise ValueError(f"unaccounted nested mount in {path}: {child.relative_to(path)}")
            files += 1
            logical += data.st_size
            size = data.st_blocks * 512
            allocated += size
            key = data.st_dev, data.st_ino
            if key not in counted:
                unique_allocated += size
                counted.add(key)
    return item | dict(files=files, logical_bytes=logical, allocated_per_entry_bytes=allocated,
                       unique_inode_allocated_bytes=unique_allocated, unresolved_symlinks=links)


def image_inventory(ids, env=None):
    images = []
    for image in sorted(ids):
        cmd = ["docker", "image", "inspect", image, "--format", "{{json .}}"]
        result = subprocess.run(cmd, text=True, capture_output=True, timeout=12, env=env)
        if result.returncode:
            images.append(dict(image_id=image, inspect_error=result.stderr.strip()))
            continue
        row = json.loads(result.stdout)
        if row["Id"] != image:
            raise ValueError("Docker returned a different image identity")
        images.append(dict(image_id=image, docker_inspect_size_bytes=row["Size"],
                           rootfs_layers=row["RootFS"]["Layers"]))
    return images


def ledger(plans, docker_environment=None):
    node = socket.gethostname().split(".")[0]
    role = ROLES[node]
    paths = {key: {} for key in ("checkpoint", "store", "jit")}
    images = set()
    origins = []
    for raw in plans:
        plan = json.loads(raw)
        if plan["role"] != role:
            raise ValueError("each plan must be inspected on its owning P/D host")
        origins.append(dict(run_id=plan["run_id"], plan_sha256=sha256(raw).hexdigest()))
        for model, worker in plan["workers"].items():
            images.add(worker["image_id"])
            paths["checkpoint"].setdefault(worker["checkpoint"], set()).add(model)
            for mount in worker.get("mounts_rw", ()):
                if mount["target"] == "/pd-jit":
                    paths["jit"].setdefault(mount["source"], set()).add(model)
        if plan.get("store_sidecar"):
            images.add(plan["store_sidecar"]["image_id"])
        for model, worker in plan.get("store_workers", {}).items():
            images.add(worker["image_id"])
            paths["store"].setdefault(worker["store_artifact"]["path"], set()).add(model)

    collected = {}
    for category, entries in paths.items():
        counted = set()
        collected[category] = []
        for name, models in sorted(entries.items()):
            path = Path(name)
            row = medium(path) if category == "checkpoint" else directory_footprint(path, counted)
            collected[category].append(row | dict(models=sorted(models)))
    return dict(host=node, role=role, inputs=origins, images=image_inventory(images, docker_environment), paths=collected)


def readback_formal_b2(root):
    from v6_round import archive_disk_ledger

    run = root.name
    result_path = root / "result.json"
    result_bytes = result_path.read_bytes()
    result = json.loads(result_bytes)
    release = result["release"]
    if (result["baseline"] != "B2" or result["run_id"] != run or result["passed"] is not True
            or result["protocol"] not in {"v7-b2", "v7-b2-production-closure"}
            or release["passed"] is not True or release["common_zero_seconds"] < 60):
        raise ValueError("disk readback needs an accepted formal B2 run")
    role_plans = {}
    for role in ("P", "D"):
        raw = (root / f"plan-{role}.json").read_bytes()
        plan = json.loads(raw)
        if (plan["run_id"] != run or plan["role"] != role or plan["baseline"] != "B2"
                or plan["v7_config_lock_sha256"] != result["v7_config_lock_sha256"] or plan["weight_store_gib"] != 0):
            raise ValueError(f"{role} disk readback plan does not match the B2 result")
        role_plans[role] = raw
    started = time.time_ns()
    released = max(node["after"]["wall_ns"] for node in release["nodes"].values())
    if started < released:
        raise ValueError("disk readback must follow the two-node release")
    # 原始轮次目录保持只读。用相同计划调用双端本地盘与专用 Docker 账本。
    with TemporaryDirectory() as work:
        stage = Path(work) / run
        stage.mkdir()
        for role, raw in role_plans.items():
            (stage / f"plan-{role}.json").write_bytes(raw)
        entry = archive_disk_ledger(stage)
        data = (stage / entry["path"]).read_bytes()
        if sha256(data).hexdigest() != entry["sha256"]:
            raise ValueError("disk ledger changed during readback")
    if result_path.read_bytes() != result_bytes or any((root / f"plan-{role}.json").read_bytes() != raw
                                                      for role, raw in role_plans.items()):
        raise ValueError("archived B2 inputs changed during disk readback")
    return dict(schema="v7-b2-disk-readback", run_id=run, result_sha256=sha256(result_bytes).hexdigest(),
                started_wall_ns=started, collected_wall_ns=time.time_ns(), roles=json.loads(data))


def main():
    parser = ArgumentParser(description=__doc__)
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--plans", nargs="+", type=Path)
    source.add_argument("--nvme-plan", type=Path)
    source.add_argument("--nvme-hash", nargs="+", type=Path)
    source.add_argument("--readback-b2", type=Path, help="inventory the plans of a released formal B2 run")
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    if args.nvme_plan:
        report = nvme_preflight(args.nvme_plan.read_bytes())
    elif args.nvme_hash:
        report = nvme_hashes(args.nvme_hash)
    elif args.readback_b2:
        report = readback_formal_b2(args.readback_b2.resolve(strict=True))
    else:
        report = ledger([path.read_bytes() for path in args.plans])
    with args.output.open("x", encoding="utf-8") as output:
        json.dump(report, output, indent=2)
        output.write("\n")


if __name__ == "__main__":
    main()
