"""Read target weight residency and JIT metadata without preheating weights."""
import json
import os
from pathlib import Path
import subprocess
import sys
import time
import uuid

from cache_admission import HELPER_REPO, cache_helper
from v6_local_worker import docker_env
from sample_memory import b1_container_memory, host_memory
from v6_plan import read
from v7_disk_ledger import checkpoint_shards
from v7_prepare import cache_snapshot


def weight_files(source, store):
    files = sorted(source.rglob('tensor.data_*')) if store else checkpoint_shards(source)
    if not files:
        raise ValueError(f'empty target weight inventory: {source}')
    return files


def weight_pages(source, store, end, files=None):
    helper = cache_helper()
    resident, total = 0, 0
    rows = []
    bitmask = bytes(i & 1 for i in range(256))
    source = source.resolve(strict=True)
    for file in weight_files(source, store) if files is None else files:
        if time.monotonic_ns() >= end:
            raise TimeoutError('target residency metadata scan exceeded the segment deadline')
        resolved = file.resolve(strict=True)
        if not resolved.is_relative_to(source):
            raise ValueError(f'target weight escaped the verified bind: {file}')
        info = helper.source_stat(resolved)
        page, flags = helper.mincore_file(resolved, info)
        count = flags.translate(bitmask).count(b'\x01')
        rows.append(dict(path=str(file), bytes=info['bytes'], page_size=page, total_pages=len(flags),
                         resident_pages=count))
        resident += count
        total += len(flags)
    return dict(kind='store_input_files' if store else 'safetensors', source=str(source),
                total_pages=total, resident_pages=resident, resident_ratio=resident/total, files=rows,
                visibility=helper.mincore_identity())


def scan_in_runc(role, image, source, store, end):
    env, _ = docker_env(role)
    name = 'pd-ext-mincore-' + uuid.uuid4().hex
    runtime = Path(__file__).resolve().parent
    cmd = ['docker', 'run', '--rm', '--name', name, '--runtime', 'runc',
           '--user', '0:0', '--cap-drop', 'ALL', '--cap-add', 'FOWNER',
           '--security-opt', 'no-new-privileges', '--network', 'none', '--read-only',
           '--env', 'NVIDIA_VISIBLE_DEVICES=void', '--env', 'CUDA_VISIBLE_DEVICES=',
           '--log-opt', 'max-size=100m', '--log-opt', 'max-file=3', '--workdir', str(runtime)]
    for path in (runtime, HELPER_REPO, source):
        cmd.extend(['--mount', f'type=bind,source={path},target={path},readonly'])
    scanner = ('import json, sys; from pathlib import Path; from observe_target import weight_pages; '
               'print(json.dumps(weight_pages(Path(sys.argv[1]), sys.argv[2]=="1", int(sys.argv[3]))))')
    cmd.extend(['--entrypoint', 'python3', image, '-B', '-c', scanner, str(source), str(int(store)), str(end)])
    remaining = (end - time.monotonic_ns()) / 1e9
    if remaining <= 0:
        raise TimeoutError('no time remains for the target residency probe')
    try:
        raw = subprocess.check_output(cmd, env=env, text=True, timeout=remaining)
    except subprocess.TimeoutExpired:
        subprocess.run(['docker', 'rm', '-f', name], env=env, timeout=8, check=False,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        raise
    return json.loads(raw)


def capture(plan, index, seconds, *, jit_only=False, run_root=None):
    start = time.monotonic_ns()
    end = start + int(seconds*1e9)
    step = plan['steps'][index]
    code = step['model']
    store = step['action'] == 'start_store_new_worker'
    spec = plan['store_workers' if store else 'workers'][code]
    cache, = (m['source'] for m in spec['mounts_rw'] if m['target'] == '/pd-jit')
    report = dict(ok=True, mode=step['action'], role=plan['role'], monotonic_start_ns=start,
                  jit=cache_snapshot(Path(cache)), run_id=plan['run_id'], step=index)
    if not jit_only and index:
        source = Path(spec['store_artifact']['path'] if store else spec['checkpoint'])
        files = weight_files(source, store)
        # P 端旧 Kimi Store 文件归 root。用无 GPU 只读容器测同一批 inode，避免 mincore 假全热。
        if any(path.stat().st_uid != os.geteuid() for path in files):
            report['weight_pages'] = scan_in_runc(plan['role'], spec['image_id'], source, store, end)
        else:
            report['weight_pages'] = weight_pages(source, store, end, files)
    if not jit_only and run_root is not None:
        begin = time.monotonic_ns()
        mem = host_memory()
        retries, latency = [], []
        containers = b1_container_memory(run_root, min(end, begin+1_000_000_000), retries, latency)
        raw = subprocess.check_output(['nvidia-smi','--query-gpu=index,memory.used',
                                      '--format=csv,noheader,nounits'],text=True,timeout=8)
        used = dict(tuple(int(v) for v in row.split(',')) for row in raw.splitlines())
        if set(used) != set(range(8)) or min(used.values()) < 0:
            raise ValueError('standby sample does not cover all eight local GPUs')
        live = sorted({row['service'].removeprefix('worker-') for row in containers
                       if row['service'].startswith('worker-') and row.get('exited') is not True})
        report['standby'] = dict(monotonic_begin_ns=begin, monotonic_end_ns=time.monotonic_ns(),
                                 host_bytes=mem, containers=containers, retries=retries, slow_cgroup_reads=latency,
                                 hbm_by_gpu_mib=used, live_models=live)
    report['monotonic_end_ns'] = time.monotonic_ns()
    return report


if __name__ == '__main__':
    path = Path(sys.argv[1])
    print(json.dumps(capture(read(path), int(sys.argv[2]), float(sys.argv[3]),
                             jit_only=sys.argv[4:] == ['--jit-only'],
                             run_root=path.parent if path.name == 'local-plan.json' else None)))
