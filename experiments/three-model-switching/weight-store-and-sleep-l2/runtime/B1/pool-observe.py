#!/usr/bin/env python3
"""Plan and verify the P-side LMCache Host KV pool for 384 or 813 GiB."""

import argparse
import ctypes
import hashlib
import json
import mmap
import os
from pathlib import Path
import re
import socket
import sys
import time


PROJECT = Path("@@PROJECTS_ROOT@@/pd-1p1d-baselines")
RUNS = Path("@@VOLUME_2@@@@ACCOUNT_SUFFIX@@/pd-1p1d-baselines/runs")
RUNTIME = Path("@@VOLUME_0@@@@ACCOUNT_SUFFIX@@/glm53-store-bridge.ZY0JHwah/runtime-dist-packages")
HISTORY = RUNTIME.parent / "joint-b2-control.OtdU9n"
OVERLAY = HISTORY / "formal-nostore-813-reference/overlay"
IMAGE = "sha256:d076d77d8dade699041dbcb6bb989a058e51b532e6367f13f80b5a4e63ee5c53"
POOL_GIB = 384
POOL_BYTES = POOL_GIB << 30
POOL_MODES = {384: "cuda_pinned", 813: "anonymous_fallback"}
PIN_FAILURE_LOG = "pin_memory failed for chunk at ptr=%#x size=%d; DMA performance may be degraded"
PAGE_SIZE = os.sysconf("SC_PAGE_SIZE")
RESIDENCY_BITS = bytes(value & 1 for value in range(256))


def check_sha(path, expected):
    if hashlib.sha256(path.read_bytes()).hexdigest() != expected:
        raise ValueError(f"historical source drift: {path}")


def launch_plan(run_id, gpu_ids, pool_gib=POOL_GIB):
    if type(pool_gib) is not int or pool_gib not in POOL_MODES:
        raise ValueError("Host KV size must be 384 or 813 GiB")
    if socket.gethostname().split(".")[0] not in {"@@P_HOST@@", "@@P_HOST@@"}:
        raise ValueError("the 1B Host KV pool runs only on @@P_HOST@@")
    if re.fullmatch(r"PD-V6-(?:B1|B2)-[A-Z0-9-]+-\d{8}T\d{6}Z", run_id):
        if pool_gib != 813:
            raise ValueError("v6 requires the 813 GiB Host KV pool")
    elif not re.fullmatch(r"PD-1[BC]-\d{8}T\d{6}Z", run_id):
        raise ValueError("invalid PD run ID")
    if len(gpu_ids) != 8 or len(set(gpu_ids)) != 8 or any(
        not re.fullmatch(r"GPU-(?:[0-9a-f]{8}-)(?:[0-9a-f]{4}-){3}[0-9a-f]{12}", gpu)
        for gpu in gpu_ids
    ):
        raise ValueError("expected eight distinct GPU UUIDs in P worker order")
    check_sha(HISTORY / "mixed_glm51.py",
              "881b88fdfc888adf12aa4cd404c76b65af5885b793891bffe247ca8c18f0d132")
    check_sha(OVERLAY / "b2_shared_lmcache_server.py",
              "177d9eea9eae8205d2bec55c449476ae788a05cbe6a1f7215f2eb99af9e768a9")
    sys.path.insert(0, str(HISTORY))
    from mixed_glm51 import lmcache_command

    root = RUNS / run_id
    command = lmcache_command(
        root, gpu_ids, {"image_id": IMAGE, "python": "/usr/bin/python3"},
        RUNTIME, pool_gib=pool_gib,
    )
    command[command.index(IMAGE):command.index(IMAGE)] = [
        "--ulimit", "nofile=8192:8192",
        "--log-driver", "json-file", "--log-opt", "max-size=100m", "--log-opt", "max-file=3",
        "--label", f"pd.run={run_id}",
        "--label", "pd.service=lmcache",
        "--mount", f"type=bind,src={OVERLAY},dst=/joint,readonly",
        "--mount", f"type=bind,src={PROJECT / 'phase1b_lmcache.py'},dst=/pd1b.py,readonly",
        "--mount", f"type=bind,src={root / 'lmcache-fd'},dst=/joint-ipc",
        "-e", "PYTHONPATH=/joint",
        "-e", f"LMCACHE_MAX_LOCAL_CPU_SIZE={pool_gib}.0",
        "-e", "V11_B2_LMCACHE_FD_SOCKET=/joint-ipc/kv.sock",
    ]
    index = command.index("lmcache.v1.multiprocess.http_server")
    command[index - 1:index + 1] = ["/pd1b.py", "--inside"]
    return {"argv": command, "required_directories": [str(root / "lmcache"),
                                                       str(root / "lmcache-fd")],
            "pool_gib": pool_gib, "pool_bytes": pool_gib << 30, "expected_mode": POOL_MODES[pool_gib],
            "probe_url": "http://127.0.0.1:19100",
            "zmq_url": "tcp://127.0.0.1:18555"}


def full_registration(ranges, size, page_size=PAGE_SIZE):
    end = 0
    for start, length in sorted(ranges):
        if type(start) is not int or type(length) is not int or start != end or length <= 0 or length % page_size:
            return False
        end += length
    return end == size


def resident_bytes(base, size):
    if base % PAGE_SIZE or size % PAGE_SIZE or size <= 0:
        raise ValueError("mincore requires a nonempty page-aligned allocation")
    libc = ctypes.CDLL(None, use_errno=True)
    libc.mincore.argtypes = (ctypes.c_void_p, ctypes.c_size_t, ctypes.c_void_p)
    libc.mincore.restype = ctypes.c_int
    resident_pages = 0
    # mincore 查询同一注册地址的驻留页，分块限制检测本身的内存开销。
    for offset in range(0, size, 1 << 30):
        span = min(size - offset, 1 << 30)
        vector = ctypes.create_string_buffer(span // PAGE_SIZE)
        if libc.mincore(base + offset, span, vector) != 0:
            error = ctypes.get_errno()
            raise OSError(error, os.strerror(error))
        resident_pages += vector.raw.translate(RESIDENCY_BITS).count(b"\x01")
    return resident_pages * PAGE_SIZE


def anonymous_mapping_bytes(base, size):
    covered = 0
    with Path("/proc/self/maps").open() as maps:
        for line in maps:
            address, perms, _, device, inode, *name = line.split(maxsplit=5)
            start, end = (int(value, 16) for value in address.split("-"))
            overlap = min(end, base + size) - max(start, base)
            if overlap <= 0:
                continue
            label = name[0].strip() if name else ""
            if perms != "rw-p" or device != "00:00" or inode != "0" or (
                label and label != "[heap]" and not label.startswith("[anon:")
            ):
                raise ValueError("Host KV fallback does not use private writable anonymous memory")
            covered += overlap
    if covered != size:
        raise ValueError("anonymous mappings do not cover the whole Host KV arena")
    return covered


def observe_pin_failures(logger):
    failures = set()

    def capture(record):
        if record.msg == PIN_FAILURE_LOG:
            failures.add(record.args)
        return True

    logger.addFilter(capture)
    return failures


def check_pool_receipt(record, pool_gib=POOL_GIB, *, legacy_384=False):
    if type(pool_gib) is not int or pool_gib not in POOL_MODES:
        raise ValueError("Host KV size must be 384 or 813 GiB")
    size = pool_gib << 30
    if (record.get("error") or record.get("expected_bytes") != size or record.get("configured_bytes") != size
            or any(type(record.get(key)) is not int or record[key] <= 0
                   for key in ("pid", "page_size", "started_ns", "completed_ns"))
            or record["started_ns"] > record["completed_ns"]):
        raise ValueError("invalid Host KV pool identity, timing or allocation size")
    old = legacy_384 and pool_gib == 384 and "pool_gib" not in record
    if not old and (type(record.get("pool_gib")) is not int or record["pool_gib"] != pool_gib
                    or record.get("mode") != POOL_MODES[pool_gib]
                    or record.get("pool_ready") is not True):
        raise ValueError("Host KV receipt does not match the selected pool mode")
    if pool_gib == 384:
        if not (record.get("pin_passed") is True and record.get("same_buffer_resident_bytes") == size
                and full_registration(record["registered_ranges"], size, record["page_size"])
                and (old or record.get("registered_pinned_bytes") == size)):
            raise ValueError("384 GiB CUDA registration or same-buffer page residency failed")
    elif not (record.get("pin_passed") is False and record.get("registered_ranges") == []
              and type(record.get("registered_pinned_bytes")) is int and record["registered_pinned_bytes"] == 0
              and record.get("same_buffer_resident_bytes") is None and record.get("anonymous_mapping_bytes") == size
              and record.get("pin_failure") == {"operation": "cudaHostRegister", "offset_bytes": 0,
                                                "size_bytes": size, "outcome": "failed"}):
        raise ValueError("813 GiB must show whole-buffer registration failure and anonymous fallback")
    return record


def verify_pin(manager, pool_gib, failed_registrations, output_path=Path("/output/physical-pin.json")):
    started_ns = time.monotonic_ns()
    size = pool_gib << 30
    receipt = {"pid": os.getpid(), "page_size": PAGE_SIZE, "expected_bytes": size,
               "pool_gib": pool_gib, "mode": POOL_MODES[pool_gib], "started_ns": started_ns,
               "pin_passed": False, "pool_ready": False}
    try:
        config = manager._l1_config.memory_config
        allocator = manager._l1_manager._memory_manager._allocator
        receipt["configured_bytes"] = config.size_in_bytes
        if not (config.use_lazy and type(allocator).__name__ == "LazyMemoryAllocator"
                and config.size_in_bytes == config.init_size_in_bytes
                == allocator._curr_size == allocator._final_size == size):
            raise ValueError(f"expected a fixed {pool_gib} GiB lazy L1 allocation")
        base = allocator.get_underlying_buffer().data_ptr()
        # LMCache only adds ranges when cudaHostRegister succeeds.
        ranges = [(pointer - base, length) for pointer, length in allocator._pin_record]
        receipt["registered_ranges"] = ranges
        receipt["registered_pinned_bytes"] = sum(length for _, length in ranges)
        if pool_gib == 384:
            if not full_registration(ranges, size):
                raise ValueError("successful CUDA host registrations do not cover the complete pool")
            receipt["same_buffer_resident_bytes"] = resident_bytes(base, size)
            if receipt["same_buffer_resident_bytes"] != size:
                raise ValueError("the complete registered buffer is not physically resident")
            receipt["pin_passed"] = True
        else:
            if ranges or (base, size) not in failed_registrations:
                raise ValueError("813 GiB fallback requires an observed full-arena CUDA registration failure")
            receipt["pin_failure"] = {"operation": "cudaHostRegister", "outcome": "failed",
                                      "offset_bytes": 0, "size_bytes": size}
            receipt["anonymous_mapping_bytes"] = anonymous_mapping_bytes(base, size)
            receipt["same_buffer_resident_bytes"] = None
            with (output_path.parent/"numa-pool-pages.json").open("x") as evidence:
                json.dump(dict(base_address=base,bytes=size,resident_bytes=resident_bytes(base,size),
                               registered_pinned_bytes=0),evidence)
                evidence.write("\n")
        receipt["pool_ready"] = True
    except (AttributeError, OSError, ValueError) as error:
        receipt["error"] = str(error)
        raise
    finally:
        receipt["completed_ns"] = time.monotonic_ns()
        with output_path.open("x") as output:
            json.dump(receipt, output, indent=2)
            output.write("\n")


def self_test():
    with mmap.mmap(-1, 3 * PAGE_SIZE, flags=mmap.MAP_PRIVATE | mmap.MAP_ANONYMOUS) as area:
        base = ctypes.addressof(ctypes.c_char.from_buffer(area))
        assert resident_bytes(base, len(area)) == 0
        area[0] = 1
        area[2 * PAGE_SIZE] = 1
        assert resident_bytes(base, len(area)) == 2 * PAGE_SIZE
    assert full_registration([(0, PAGE_SIZE), (PAGE_SIZE, PAGE_SIZE)], 2 * PAGE_SIZE)
    assert not full_registration([(0, PAGE_SIZE)], 2 * PAGE_SIZE)
    assert not full_registration([(0, PAGE_SIZE), (0, PAGE_SIZE)], 2 * PAGE_SIZE)
    print("1B_PIN_RESIDENCY_CPU_OK")


def main():
    if sys.argv[1:2] == ["--inside"]:
        del sys.argv[1]
        from functools import partial

        import b2_shared_lmcache_server as server
        from lmcache.v1.memory_allocators import lazy_memory_allocator

        selected = os.environ["LMCACHE_MAX_LOCAL_CPU_SIZE"]
        modes = {f"{size}.0": size for size in POOL_MODES}
        if selected not in modes:
            raise ValueError("Host KV size must be 384.0 or 813.0 GiB")
        failed = observe_pin_failures(lazy_memory_allocator.logger)
        server.log_l1_pin = partial(verify_pin, pool_gib=modes[selected], failed_registrations=failed)
        server.main()
        return
    parser = argparse.ArgumentParser(description=__doc__)
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument("--plan", nargs=2, metavar=("RUN_ID", "GPU_UUIDS"))
    action.add_argument("--self-test", action="store_true")
    action.add_argument("--check-ready", type=Path, metavar="POOL_RECEIPT")
    parser.add_argument("--pool-gib", type=int, choices=POOL_MODES, default=POOL_GIB)
    args = parser.parse_args()
    if args.self_test:
        self_test()
    elif args.check_ready:
        check_pool_receipt(json.loads(args.check_ready.read_text()), args.pool_gib)
    else:
        run_id, gpu_csv = args.plan
        print(json.dumps(launch_plan(run_id, gpu_csv.split(","), args.pool_gib), indent=2))


if __name__ == "__main__":
    main()
