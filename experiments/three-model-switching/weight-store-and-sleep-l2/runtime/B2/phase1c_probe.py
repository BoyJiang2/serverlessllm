"""Kimi cold probe, both original workers through Sleep L2, then warmed probe."""
from concurrent.futures import ThreadPoolExecutor
from functools import partial
import json
from pathlib import Path
import sys
import time
import subprocess

from phase1b_probe import route_case, wait_native, verify_same_request
from phase1c_peer import peer_call
from phase1c_transition import transition


P_RUNS = Path('@@VOLUME_2@@@@ACCOUNT_SUFFIX@@/pd-1p1d-baselines/runs')
D_RUNS = Path('@@VOLUME_1@@@@ACCOUNT_SUFFIX@@/pd-1p1d-baselines/runs')


def capture_vram(root, label, deadline_ns):
    query = ['nvidia-smi', '--query-gpu=uuid,memory.used', '--format=csv,noheader,nounits']
    commands = {
        'P': query,
        'D': ['ssh', '-T', '-o', 'BatchMode=yes', '-o', 'StrictHostKeyChecking=yes',
              '-o', 'ConnectTimeout=7', '@@D_ADDRESS@@', *query],
    }

    def snapshot(role):
        # D 端显存快照只读，SSH 短暂失联可再查一次，原截止时间不变。
        attempts = 2 if role == 'D' else 1
        for attempt in range(1, attempts + 1):
            begin = time.monotonic_ns()
            timeout = min(12, (deadline_ns - begin) / 1e9)
            if timeout <= 0:
                raise TimeoutError(f'deadline before {label}')
            try:
                result = subprocess.run(commands[role], capture_output=True, text=True, timeout=timeout)
                if role == 'D' and result.returncode == 255:
                    result.check_returncode()
            except (subprocess.TimeoutExpired, subprocess.CalledProcessError) as error:
                if role != 'D':
                    raise
                note = dict(role=role, attempt=attempt, error=type(error).__name__,
                            started_ns=begin, finished_ns=time.monotonic_ns(),
                            timeout_s=timeout, detail=str(error))
                for name in ('stdout', 'stderr'):
                    value = getattr(error, name, None)
                    note[name] = value.decode('utf-8', errors='replace') if isinstance(value, bytes) else value
                with (root / f'vram-{label}-{role}-attempt-{attempt:02d}.json').open('x') as stream:
                    json.dump(note, stream, indent=2)
                if attempt == attempts or time.monotonic_ns() >= deadline_ns:
                    raise
            else:
                end = time.monotonic_ns()
                break
        with (root / f'vram-{label}-{role}.txt').open('x') as stream:
            stream.write(result.stdout)
        if result.stderr:
            with (root / f'vram-{label}-{role}.stderr').open('x') as stream:
                stream.write(result.stderr)
        result.check_returncode()
        pairs = [tuple(part.strip() for part in line.split(',', 1)) for line in result.stdout.splitlines()]
        memory = {uuid: int(value) for uuid, value in pairs}
        if (len(pairs) != 8 or len(memory) != 8
                or not all(uuid.startswith('GPU-') and used >= 0 for uuid, used in memory.items())):
            raise ValueError(f'{label} {role} does not contain eight unique GPU memory samples')
        return dict(started_ns=begin, finished_ns=end, memory_used_mib=memory)

    with ThreadPoolExecutor(max_workers=2) as pool:
        return dict(zip(commands, pool.map(snapshot, commands)))


def run_probe(run_id, root, ready_deadline, run_deadline):
    if root != P_RUNS / run_id:
        raise ValueError('1C probe requires its P-local run root')
    cold = wait_native(root, route_case(run_id, root, ready_deadline, 'cold'))
    limit = time.monotonic_ns() + int((run_deadline - time.time()) * 1e9)
    vram_before = capture_vram(root, 'before-sleep', limit)

    def asleep():
        vram_sleep = capture_vram(root, 'sleeping', limit)
        for role, before in vram_before.items():
            before = before['memory_used_mib']
            after = vram_sleep[role]['memory_used_mib']
            if before.keys() != after.keys() or not all(after[key] < used for key, used in before.items()):
                raise ValueError(f'{role} did not release memory on every GPU in Sleep L2')
        with (root / 'sleep-vram.json').open('x') as stream:
            json.dump(dict(before=vram_before, sleeping=vram_sleep), stream, indent=2)

    endpoint = partial(peer_call, root / 'control/engine.sock', D_RUNS / run_id / 'control/engine.sock')
    transition(root / 'router.lock', root / 'transition', endpoint,
               {role: f'{run_id}-{role}-K' for role in 'PD'}, 1, limit, after_sleep=asleep)
    if time.time() + 120 >= run_deadline:
        raise TimeoutError('Insufficient remaining time for the post-wake request and Host KV verification')
    warm = wait_native(root, route_case(run_id, root, run_deadline - 90, 'warm'), cold)
    verify_same_request(root)
    with (root / 'phase1b-probe-pair.json').open('x') as stream:
        json.dump(dict(run_id=run_id, passed=True, cold=cold, warm=warm), stream, indent=2)


if __name__ == '__main__':
    run, path, ready, end = sys.argv[1:]
    run_probe(run, Path(path), int(ready), int(end))
