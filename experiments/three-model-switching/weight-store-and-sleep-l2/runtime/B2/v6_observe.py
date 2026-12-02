"""v6 双机 1Hz 内存采样与轮末显存释放取证。"""
from argparse import ArgumentParser, Namespace
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
import json
import os
from pathlib import Path
import re
import select
import shlex
import signal
import socket
import subprocess
import sys
import time

from audit_release import audit
from phase1b_lmcache import check_pool_receipt
from sample_memory import (GIB, LIMIT, SECOND, B1_MIN_AVAILABLE, b1_abort_path, b1_memory_policy,
                           check_b1_memory, clock_passes, clock_receipt, combined_audit, host_limit_ok, host_memory)
from v6_local_worker import HANDOFF, docker_env, gated, save
from v6_plan import BASE, IP, LOCAL, NODES, RUN, digest, read


ROLES = ('P', 'D')
RELEASE_SAMPLES = 80
SSH = ['ssh', '-T', '-o', 'BatchMode=yes', '-o', 'StrictHostKeyChecking=yes', '-o', 'ConnectTimeout=8',
       '-o', 'ServerAliveInterval=5', '-o', 'ServerAliveCountMax=2', IP['D']]
SCRIPT = str(Path(__file__).resolve())
SAMPLE = str(BASE/'sample_memory.py')


def roots(run_id, role):
    if not re.fullmatch(RUN, run_id):
        raise ValueError('invalid v6 run identifier')
    return LOCAL[role]/'runs'/run_id


def command(role, *args):
    argv = [str(x) for x in args]
    return argv if role == 'P' else SSH + [shlex.join(argv)]


def local_admission(run_id, role, *, cleanup=False):
    run = roots(run_id, role)
    if run.resolve() != run or not run.is_dir() or run.stat().st_uid != os.getuid():
        raise ValueError(f'{role} needs its owned non-symlink run directory')
    admission = read(run/'gpu-admission.json')
    gated(admission, run_id, role, stopping=cleanup)
    if cleanup:
        takeover = admission.get('handoff')
        if (takeover == 'prism' and (not HANDOFF.is_file() or digest(HANDOFF) != admission.get('handoff_sha256'))
                or takeover == 'explicit_user_handoff' and not admission.get('handoff_message')
                or takeover not in ('prism', 'explicit_user_handoff')
                or admission.get('user_notified_before_gpu') is not True):
            raise ValueError('release observation requires the recorded GPU handoff')
    return run, admission


def pair(fn):
    with ThreadPoolExecutor(max_workers=2) as executor:
        jobs = {role:executor.submit(fn, role) for role in ROLES}
        return {role:job.result() for role,job in jobs.items()}


def sampler_local(run_id, role, start_wall_ns, max_seconds):
    root, _ = local_admission(run_id, role)
    env, _ = docker_env(role)
    args = ['python3', '-B', SAMPLE, 'sample', '--run-id', run_id, '--start-wall-ns', str(start_wall_ns),
            '--max-seconds', str(max_seconds)]
    trace = root/f'memory-{role}-1s.jsonl'
    ready = root/f'memory-{role}-ready.json'
    with (root/f'memory-{role}-sampler.log').open('x') as log:
        child = subprocess.Popen(args, stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT, env=env)
        announced = False
        position = 0
        stopping = False

        def request_stop(*_):
            nonlocal stopping
            stopping = True

        signal.signal(signal.SIGTERM, request_stop)
        signal.signal(signal.SIGHUP, request_stop)
        try:
            while child.poll() is None:
                if stopping or select.select([sys.stdin.buffer], [], [], .2)[0]:
                    return
                if trace.is_file():
                    # 采样器正在追加 JSONL。只检查已完整写入的记录。
                    with trace.open() as stream:
                        stream.seek(position)
                        while line := stream.readline():
                            if not line.endswith('\n'):
                                break
                            position = stream.tell()
                            row = json.loads(line)
                            host = row.get('host_bytes', {})
                            if {'MemTotal', 'MemAvailable'} <= host.keys():
                                used = host['MemTotal']-host['MemAvailable']
                                if not host_limit_ok(run_id, host):
                                    if b1_memory_policy(run_id):
                                        marker = b1_abort_path(run_id, role)
                                        if not marker.exists():
                                            incident = dict(run_id=run_id, role=role, sample=row,
                                                            min_available_limit_bytes=B1_MIN_AVAILABLE)
                                            pending = marker.with_suffix('.pending')
                                            save(pending, incident)
                                            pending.replace(marker)
                                            save(root/f'memory-{role}-below-floor.json', incident)
                                    else:
                                        save(root/f'memory-{role}-over-limit.json', dict(host_used_bytes=used, sample=row))
                                        raise ValueError(f'{role} host memory exceeded 1750 GiB')
                if not announced and ready.is_file():
                    receipt = read(ready)
                    if ((receipt['role'], receipt['run_id'], receipt['pid'], receipt['start_wall_ns'])
                            != (role, run_id, child.pid, start_wall_ns)):
                        raise ValueError('sampler readiness record differs from this process')
                    print(json.dumps(receipt), flush=True)
                    announced = True
            raise RuntimeError(f'{role} sampler exited before requested stop ({child.returncode})')
        finally:
            if child.poll() is None:
                child.terminate()
                try:
                    child.wait(timeout=8)
                except subprocess.TimeoutExpired:
                    child.kill()
                    child.wait()


@dataclass
class MemoryHandle:
    run_id: str
    start_ns: int
    deadline_wall: float
    root: Path
    processes: dict
    begin_ns: int = 0


def check_memory(handle):
    check_b1_memory(handle.run_id)
    for role, process in handle.processes.items():
        if process.poll() is not None:
            raise RuntimeError(f'{role} memory observer exited early. See memory-{role}-driver.log')


def stop_memory(handle):
    errors = {}
    for process in handle.processes.values():
        if process.stdin is not None:
            process.stdin.close()
    for role,process in handle.processes.items():
        try:
            rc = process.wait(timeout=12)
        except subprocess.TimeoutExpired:
            process.terminate()
            errors[role] = 'sampler transport stopped responding'
            try:
                rc = process.wait(timeout=8)
            except subprocess.TimeoutExpired:
                process.kill()
                rc = process.wait()
        if rc:
            errors.setdefault(role, f'sampler transport exit {rc}')
        if process.stdout is not None:
            process.stdout.close()
    return errors


def start_memory(run_id, deadline_wall):
    if NODES[socket.gethostname().split('.')[0]] != 'P':
        raise ValueError('P hosts the v6 memory coordinator')
    root, _ = local_admission(run_id, 'P')
    start_ns = (time.time_ns()//SECOND+10)*SECOND
    duration = int(deadline_wall-start_ns/SECOND)
    if duration < 4:
        raise ValueError('insufficient remaining time for synchronized sampling')
    handle = MemoryHandle(run_id, start_ns, deadline_wall, root, {})
    try:
        for role in ROLES:
            argv = command(role, 'python3', '-B', SCRIPT, 'sample-local', run_id, start_ns, duration)
            with (root/f'memory-{role}-driver.log').open('x') as log:
                handle.processes[role] = subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                                          stderr=log, text=True)
        received = {}
        ready_deadline = min(deadline_wall, start_ns/SECOND+4)
        for role,process in handle.processes.items():
            timeout = max(0, ready_deadline-time.time())
            if not select.select([process.stdout], [], [], timeout)[0] or not (line := process.stdout.readline()):
                raise TimeoutError(f'{role} sampler did not publish its first sample')
            receipt = json.loads(line)
            if (receipt['run_id'],receipt['role'],receipt['start_wall_ns']) != (run_id,role,start_ns):
                raise ValueError(f'{role} sampler start receipt does not match this round')
            received[role] = receipt
        # 为两机时钟偏差留出缓冲，这里仍在任何容器创建前。
        while time.time_ns() < max(r['first_sample_wall_ns'] for r in received.values()) + SECOND//10:
            time.sleep(.02)
        check_memory(handle)
        handle.begin_ns = time.time_ns()
        save(root/'memory-start-both.json', dict(begin_wall_ns=handle.begin_ns, start_wall_ns=start_ns, nodes=received))
        return handle
    except BaseException:
        stop_memory(handle)
        raise


def get_json(role, argv, target, timeout):
    def as_text(value):
        return value.decode(errors='replace') if isinstance(value, bytes) else value

    try:
        proc = subprocess.run(command(role, *argv), capture_output=True, text=True, timeout=timeout)
        try:
            data = json.loads(proc.stdout)
            if not isinstance(data, dict):
                raise ValueError('expected a JSON receipt object')
        except ValueError as error:
            data = dict(passed=False, error=str(error), stdout=proc.stdout, stderr=proc.stderr,
                        command_exit=proc.returncode)
        if proc.returncode:
            data = dict(passed=False, command_exit=proc.returncode, node_receipt=data, stderr=proc.stderr)
    except (OSError, subprocess.SubprocessError) as error:
        data = dict(passed=False, error=f'{type(error).__name__}: {error}',
                    stdout=as_text(getattr(error, 'stdout', None)), stderr=as_text(getattr(error, 'stderr', None)))
    save(target, data)
    return data


def finish_memory(handle, begin_ns, end_ns, services):
    if begin_ns != handle.begin_ns or not begin_ns < end_ns:
        # 即使时间窗口无效，仍须退出本次创建的两端采样进程。
        stop_memory(handle)
        raise ValueError('invalid round memory window')
    last = (end_ns-handle.start_ns+SECOND-1)//SECOND + 1
    until = min(handle.deadline_wall, (handle.start_ns+(last+1)*SECOND)/SECOND)
    while time.time() < until and all(p.poll() is None for p in handle.processes.values()):
        time.sleep(min(.2, max(0, until-time.time())))
    errors = stop_memory(handle)

    def read_audit(role):
        flags = [flag for service in (services or {}).get(role, ()) for flag in ('--require-service', service)]
        return get_json(role, ['python3', '-B', SAMPLE, 'audit', '--trace',
                              roots(handle.run_id, role)/f'memory-{role}-1s.jsonl',
                              '--window-begin-wall-ns', begin_ns, '--window-end-wall-ns', end_ns, *flags],
                        handle.root/f'memory-{role}-audit.json', 12)

    rows = pair(read_audit)
    if all(r.get('passed') for r in rows.values()):
        report = combined_audit(Namespace(prefill=handle.root/'memory-P-audit.json',
                                          decode=handle.root/'memory-D-audit.json'))
    else:
        report = dict(run_id=handle.run_id, passed=False, prefill=rows['P'], decode=rows['D'])
    pin_path = handle.root/'lmcache/physical-pin.json'
    if pin_path.is_file():
        try:
            pin = read(pin_path)
            check_pool_receipt(pin, 813)
            report['host_kv_registered_pinned_bytes'] = {'P':pin['registered_pinned_bytes'], 'D':0}
        except (KeyError, ValueError, OSError) as error:
            report['host_kv_pin_error'] = str(error)
            report['passed'] = False
    elif services and 'lmcache' in services.get('P', ()):
        report['host_kv_pin_error'] = 'missing 813 GiB pool receipt'
        report['passed'] = False
    if handle.run_id.startswith('PD-V6-B1-'):
        from v6_sidecars import store_pin_bytes

        try:
            starts = read(handle.root/'services-start.json')
        except (OSError, ValueError):
            starts = {}
        pinned,configured,pin_errors = {},{},{}
        for role in ROLES:
            pinned[role]=configured[role]=None
            try:
                ready = starts[role]['services']['store']
                configured[role] = ready['pool_gib']<<30
                pinned[role] = store_pin_bytes(ready,handle.run_id,role)
            except (KeyError, TypeError, ValueError) as error:
                pin_errors[role] = str(error)
        report['weight_store_configured_pool_bytes'] = configured
        report['weight_store_registered_pinned_bytes'] = pinned
        if pin_errors:
            report['weight_store_pin_errors'] = pin_errors
            report['passed'] = False
    report['observer_errors'] = errors
    report['passed'] = report['passed'] and not errors
    save(handle.root/'memory-both.json', report)
    return report


def release_local(run_id, role, start_ns, cleanup_deadline_wall):
    root, admission = local_admission(run_id, role, cleanup=True)
    expected = admission['nodes'][role]['gpu_uuids']
    if (len(expected) != 8 or len(set(expected)) != 8
            or cleanup_deadline_wall > admission['nodes'][role]['booking_end_wall']
            or (start_ns+RELEASE_SAMPLES*SECOND)/SECOND > cleanup_deadline_wall):
        raise ValueError('invalid GPU observation reservation or device set')
    before = clock_receipt()
    save(root/f'release-clock-{role}-begin.json', before)
    if not clock_passes(before, 2) or time.time_ns() >= start_ns:
        raise ValueError(f'{role} release clock not synchronized or scheduled start passed')
    trace = root/f'release-{role}.txt'
    initial_mono_ns = time.monotonic_ns()+start_ns-time.time_ns()
    with trace.open('x') as raw:
        for tick in range(RELEASE_SAMPLES):
            due = initial_mono_ns+tick*SECOND
            time.sleep(max(0, (due-time.monotonic_ns())/SECOND))
            timeout = min(3., cleanup_deadline_wall-time.time())
            if timeout <= 0:
                raise TimeoutError('GPU release sampling exceeded the cleanup deadline')
            text = subprocess.check_output(['nvidia-smi', '--query-gpu=uuid,memory.used',
                                            '--format=csv,noheader,nounits'], text=True, timeout=timeout)
            rows = [tuple(x.strip() for x in row.split(',')) for row in text.splitlines()]
            values = {uuid:int(mib) for uuid,mib in rows}
            if len(rows) != 8 or set(values) != set(expected) or min(values.values()) < 0:
                raise ValueError('release sample differs from the admitted GPU set')
            raw.write(f"{time.time_ns()} {','.join(str(values[gpu]) for gpu in expected)}\n")
            raw.flush()
    after = clock_receipt()
    save(root/f'release-clock-{role}-end.json', after)
    return dict(passed=clock_passes(after, 2), role=role, run_id=run_id, trace=str(trace),
                trace_sha256=digest(trace), before=before, after=after, shmem_bytes=host_memory()['Shmem'])


def release_report(root, rows, run_id):
    for role,row in rows.items():
        if (row.get('passed') is not True or (row.get('role'),row.get('run_id')) != (role,run_id)
                or not all(clock_passes(row[k],2) for k in ('before','after'))
                or digest(root/f'release-{role}.txt') != row['trace_sha256']):
            return dict(run_id=run_id, passed=False, nodes=rows, error=f'{role} release observation incomplete')
    offsets = [abs(rows['P'][k]['clock_offset_seconds']-rows['D'][k]['clock_offset_seconds'])
               for k in ('before','after')]
    result = audit(root/'release-P.txt',root/'release-D.txt')
    result.update(run_id=run_id, nodes=rows, relative_clock_offset_seconds=max(offsets),
                  passed=result['passed'] and max(offsets)<.05)
    result['handoff_eligible'] = result['passed'] and all(r['shmem_bytes']<GIB for r in rows.values())
    return result


def release(run_id, cleanup_deadline_wall):
    if NODES[socket.gethostname().split('.')[0]] != 'P':
        raise ValueError('P hosts the v6 release coordinator')
    root, _ = local_admission(run_id, 'P', cleanup=True)
    start_ns = (time.time_ns()//SECOND+20)*SECOND
    if (start_ns+RELEASE_SAMPLES*SECOND)/SECOND > cleanup_deadline_wall:
        raise ValueError('need time for 80 synchronized samples and the common ≥60s release interval')

    def observe(role):
        return get_json(role,['python3','-B',SCRIPT,'release-local',run_id,start_ns,cleanup_deadline_wall],
                        root/f'release-{role}-node.json', cleanup_deadline_wall-time.time()+5)

    rows = pair(observe)
    if rows['D'].get('passed'):
        try:
            argv = command('D', 'cat', roots(run_id,'D')/'release-D.txt')
            try:
                data = subprocess.check_output(argv, timeout=min(30, max(1, cleanup_deadline_wall-time.time())))
            except (subprocess.TimeoutExpired, subprocess.CalledProcessError) as error:
                if isinstance(error, subprocess.CalledProcessError) and error.returncode != 255:
                    raise
                rows['D']['trace_copy_retry'] = f'{type(error).__name__}: {error}'
                data = subprocess.check_output(argv, timeout=min(30, max(1, cleanup_deadline_wall-time.time())))
            with (root/'release-D.txt').open('xb') as trace:
                trace.write(data)
        except (OSError, subprocess.SubprocessError) as error:
            rows['D'].update(passed=False, trace_copy_error=str(error))
    result = release_report(root,rows,run_id)
    save(root/'release-both.json',result)
    return result


if __name__ == '__main__':
    parser = ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=('sample-local','release-local'))
    parser.add_argument('run_id')
    parser.add_argument('start_ns', type=int)
    parser.add_argument('bound')
    cli = parser.parse_args()
    role = NODES[socket.gethostname().split('.')[0]]
    if cli.action == 'sample-local':
        sampler_local(cli.run_id,role,cli.start_ns,int(cli.bound))
    else:
        print(json.dumps(release_local(cli.run_id,role,cli.start_ns,float(cli.bound))))
