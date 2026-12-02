"""Record and audit one-second host and container memory for a PD run."""

import argparse
import json
import os
import re
import signal
import socket
import subprocess
import time
from pathlib import Path, PurePosixPath


SECOND = 10**9
GIB = 2**30
LIMIT = 1750 * GIB
B1_MIN_AVAILABLE = 50 * GIB


def b1_memory_policy(run_id):
    return run_id.startswith('PD-V6-B1-')


def use_available_floor(run_id):
    return b1_memory_policy(run_id) or run_id.startswith(('PD-V6-B2-V7A-', 'PD-V6-B2-V7B-'))


def host_limit_ok(run_id, host):
    available, total = host['MemAvailable'], host['MemTotal']
    return 0 <= available <= total and (
        available >= B1_MIN_AVAILABLE if use_available_floor(run_id) else total-available <= LIMIT)


def b1_abort_path(run_id, role):
    return Path(__file__).resolve().parent / f'.memory-abort-{run_id}-{role}.json'


def check_b1_memory(run_id):
    if not use_available_floor(run_id):
        return
    for role in ('P', 'D'):
        path = b1_abort_path(run_id, role)
        if path.is_file():
            raise ValueError(f'{role} MemAvailable below 50 GiB: {path}')
    if not host_limit_ok(run_id, host_memory()):
        raise ValueError('local MemAvailable below 50 GiB')
HOST_FIELDS = ('MemTotal', 'MemAvailable', 'AnonPages', 'SUnreclaim', 'PageTables',
               'Shmem', 'Cached', 'Active(file)', 'Inactive(file)')
NODES = {'@@P_HOST@@': ('P', 'brick2'), '@@D_HOST@@': ('D', 'brick1')}
RUN_ID = re.compile(r'[A-Za-z0-9][A-Za-z0-9._-]{0,127}\Z')
CONTAINER_ID = re.compile(r'[0-9a-f]{64}\Z')
LABEL_RUN = 'pd.run'
LABEL_SERVICE = 'pd.service'
SYSTEM_SLICE = Path('/sys/fs/cgroup/system.slice')


def docker_scope(cid):
    if not CONTAINER_ID.fullmatch(cid):
        raise ValueError('expected a full container ID')
    return SYSTEM_SLICE / f'docker-{cid}.scope'


def register_b1_container(run, service, cid):
    if not use_available_floor(run.name):
        return
    docker_scope(cid)  # 验证完整 CID 后再发布，且必须发生在 docker start 之前。
    directory = run/'memory-containers'
    directory.mkdir(exist_ok=True)
    marker = directory/f'{cid}.json'
    pending = marker.with_suffix('.pending')
    with pending.open('x') as stream:
        json.dump(dict(run_id=run.name, service=service, container_id=cid), stream)
    pending.replace(marker)


def scope_populated(scope):
    status = dict(line.split() for line in (scope/'cgroup.events').read_text().splitlines())
    return status['populated'] == '1'


def timed_cgroup_read(operation, cid, target, read, timings):
    began = time.monotonic_ns()
    try:
        return read(target)
    finally:
        elapsed = time.monotonic_ns() - began
        if elapsed >= 20_000_000:
            timings.append(dict(operation=operation, container_id=cid, elapsed_ns=elapsed))


def b1_container_memory(run, deadline_ns, retries, timings):
    # Docker 在巨量页锁定时可能阻塞。只读取启动器登记的本轮容器 scope。
    samples = []
    for marker in sorted((run/'memory-containers').glob('*.json')):
        cid = marker.stem
        scope = docker_scope(cid)
        meta = json.loads(marker.read_text())
        service = meta['service']
        if ((meta['run_id'], meta['container_id']) != (run.name, cid)
                or service not in ('store', 'lmcache', 'worker-K', 'worker-G', 'worker-D')):
            raise ValueError('cgroup journal does not belong to this B1 run')
        row = dict(container_id=cid, service=service, cgroup='/system.slice/'+scope.name,
                   attribution='launch_cid_systemd_scope')
        while time.monotonic_ns() < deadline_ns:
            before = None
            try:
                before = timed_cgroup_read('initial_stat', cid, scope, Path.stat, timings).st_ino
                if timed_cgroup_read('populated_before', cid, scope, scope_populated, timings):
                    current = int(timed_cgroup_read('memory.current', cid, scope/'memory.current', Path.read_text, timings))
                    raw = timed_cgroup_read('memory.stat', cid, scope/'memory.stat', Path.read_text, timings)
                    stat = dict(line.split() for line in raw.splitlines())
                    fields = cgroup_memory_fields(current, stat)
                    if (timed_cgroup_read('final_stat', cid, scope, Path.stat, timings).st_ino != before
                            or not timed_cgroup_read('populated_after', cid, scope, scope_populated, timings)):
                        raise FileNotFoundError('scope changed during sampling')
                    row.update(fields)
                else:
                    row.update(exited=True, scope_state='unpopulated')
                break
            except FileNotFoundError as error:
                if before is None:
                    row.update(exited=True, scope_state='absent')
                    break
                retries.append(dict(container_id=cid, reason=str(error)))
        else:
            raise TimeoutError('B1 cgroup sample exhausted its 1 Hz slot')
        samples.append(row)
    return samples


def host_memory():
    fields = {}
    for line in Path('/proc/meminfo').read_text().splitlines():
        key, _, value = line.partition(':')
        if key in HOST_FIELDS:
            amount, unit = value.split()
            if unit != 'kB':
                raise ValueError(f'Unexpected /proc/meminfo unit for {key}: {unit}')
            fields[key] = int(amount) * 1024
    return fields


def docker(deadline_ns, *args):
    command = ['docker', *args]
    remaining = (deadline_ns - time.monotonic_ns()) / SECOND
    if remaining <= 0:
        raise subprocess.TimeoutExpired(command, 0)
    return subprocess.check_output(command, text=True, timeout=remaining,
                                   stderr=subprocess.STDOUT)


def cgroup_memory_fields(current, stat):
    anon, file, shmem = (int(stat[key]) for key in ('anon', 'file', 'shmem'))
    if min(current, anon, file, shmem) < 0 or file < shmem:
        raise ValueError('Invalid cgroup anon/file/shmem counters')
    # shmem 是 file 的子集，按 v4 拆成相加与扣除两列。
    return dict(current_bytes=current, anon_bytes=anon, file_bytes=file, shmem_bytes=shmem,
                anon_plus_shmem_bytes=anon+shmem, file_minus_shmem_bytes=file-shmem)


def container_memory(run_id, deadline_ns):
    """Inventory current run labels and resolve each live PID's unified cgroup."""
    inventory = docker(deadline_ns, 'ps', '--no-trunc', '--filter', f'label={LABEL_RUN}={run_id}',
                       '--format', '{{.ID}}').splitlines()
    if not inventory:
        return []
    if not all(CONTAINER_ID.fullmatch(cid) for cid in inventory):
        raise ValueError('Docker returned an invalid container ID')
    info = docker(deadline_ns, 'inspect', '--type', 'container', '--format',
                  '{{.Id}} {{.State.Pid}} {{json (index .Config.Labels "pd.service")}}',
                  *inventory).splitlines()
    samples = []
    for line in info:
        cid, pid_text, raw_service = line.split(' ', 2)
        service, pid = json.loads(raw_service), int(pid_text)
        row = dict(container_id=cid, service=service, pid=pid)
        try:
            if not service or not isinstance(service, str):
                raise ValueError('Tagged container lacks pd.service')
            if cid not in inventory or pid < 0:
                raise ValueError('Unexpected Docker inspect result')
            if not pid:
                row['exited'] = True
            else:
                path, = [line[3:] for line in Path(f'/proc/{pid}/cgroup').read_text().splitlines()
                         if line.startswith('0::')]
                parts = PurePosixPath(path).parts
                if not path.startswith('/') or '..' in parts or cid not in path:
                    raise ValueError(f'Cgroup does not identify the container: {path}')
                row['cgroup'] = path
                directory = Path('/sys/fs/cgroup') / path.lstrip('/')
                current = int((directory / 'memory.current').read_text())
                stat = dict(line.split() for line in (directory / 'memory.stat').read_text().splitlines())
                # A PID exited or was replaced while the Docker snapshot was being read.
                latest = Path(f'/proc/{pid}/cgroup').read_text().splitlines()
                if f'0::{path}' not in latest:
                    raise ValueError('Container cgroup changed during sampling')
                row.update(cgroup_memory_fields(current, stat))
        except (OSError, ValueError, KeyError) as error:
            row['error'] = f'{type(error).__name__}: {error}'
        samples.append(row)
    if sorted(row['container_id'] for row in samples) != sorted(inventory):
        raise ValueError('Docker inventory changed during inspect')
    return samples


def sample_containers(run_id, deadline_ns, retries):
    # 容器可能在 Docker inspect 和读取 /proc 之间退出。
    while time.monotonic_ns() < deadline_ns:
        started_ns = time.monotonic_ns()
        try:
            samples = container_memory(run_id, deadline_ns)
        except subprocess.CalledProcessError as error:
            detail = (error.output or '').lower()
            if error.cmd[1] != 'inspect' or not any(
                    text in detail for text in ('no such object', 'no such container')):
                raise
            lost = [{'reason': 'Docker removed a listed container before inspect'}]
        except ValueError as error:
            if str(error) != 'Docker inventory changed during inspect':
                raise
            lost = [{'reason': str(error)}]
        else:
            errors = [row for row in samples if 'error' in row]
            if not errors or not all(row['error'].startswith(
                    ('FileNotFoundError:', 'ProcessLookupError:',
                     'ValueError: Container cgroup changed during sampling')) for row in errors):
                return samples
            lost = [{'container_id': row['container_id'], 'pid': row['pid'], 'reason': row['error']}
                    for row in errors]
        retries.append(dict(begin_monotonic_ns=started_ns, end_monotonic_ns=time.monotonic_ns(),
                            discarded=lost))
        time.sleep(min(0.04, max(0, (deadline_ns - time.monotonic_ns()) / SECOND)))
    raise TimeoutError('Container inventory did not stabilize within the 1 Hz slot')


def clock_receipt():
    try:
        output = subprocess.check_output(['chronyc', '-n', '-c', 'tracking'],
                                         text=True, stderr=subprocess.STDOUT, timeout=1)
        tracking = output.strip()
        fields = tracking.split(',')
        if len(fields) != 14:
            raise ValueError('unexpected Chrony tracking CSV')
        return dict(chrony_tracking=tracking, clock_offset_seconds=float(fields[4]), wall_ns=time.time_ns())
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        return dict(error=f'{type(error).__name__}: {error}', wall_ns=time.time_ns())


def clock_passes(clock, schema):
    return clock.get('chrony_tracking', '').endswith(',Normal') and (
        schema == 1 or abs(clock.get('clock_offset_seconds', float('inf'))) < 0.05)


def emit(stream, record):
    stream.write(json.dumps(record, separators=(',', ':')) + '\n')
    stream.flush()


def sample(args):
    node = socket.gethostname().split('.')[0]
    role, disk = NODES[node]
    base = Path(f'/data/{disk}@@ACCOUNT_SUFFIX@@/pd-1p1d-baselines/runs')
    run_dir = base / args.run_id
    run_dir.mkdir(exist_ok=True)
    if os.getuid() != 2147 or run_dir.stat().st_uid != 2147 or run_dir.resolve() != run_dir:
        raise ValueError('Sampler requires a UID 2147 local non-symlink run directory')
    if args.start_wall_ns % SECOND or args.max_seconds <= 0:
        raise ValueError('Use a whole-second UTC start and a positive bounded duration')
    trace = run_dir / f'memory-{role}-1s.jsonl'
    ready = run_dir / f'memory-{role}-ready.json'
    if ready.exists():
        raise FileExistsError(ready)
    stop = False

    def stop_signal(*_):
        nonlocal stop
        stop = True

    signal.signal(signal.SIGTERM, stop_signal)
    signal.signal(signal.SIGINT, stop_signal)
    clock = clock_receipt()
    wall_now, mono_now = time.time_ns(), time.monotonic_ns()
    first_due = mono_now + args.start_wall_ns - wall_now
    if first_due <= mono_now:
        raise ValueError('Scheduled start has already passed')
    with trace.open('x') as stream:
        emit(stream, dict(kind='start', schema=2, run_id=args.run_id, hostname=node, role=role,
                          pid=os.getpid(), start_wall_ns=args.start_wall_ns, period_ns=SECOND,
                          clock=clock))
        count = 0
        for tick in range(args.max_seconds):
            due = first_due + tick * SECOND
            while not stop and time.monotonic_ns() < due:
                time.sleep(min(.2, max(0, (due-time.monotonic_ns())/SECOND)))
            if stop:
                break
            if time.monotonic_ns() >= due + SECOND:
                continue
            begin_mono = time.monotonic_ns()
            begin_wall = time.time_ns()
            errors = []
            try:
                host = host_memory()
                if set(host) != set(HOST_FIELDS):
                    errors.append('Missing /proc/meminfo: ' + ','.join(sorted(set(HOST_FIELDS)-host.keys())))
            except (OSError, ValueError) as error:
                errors.append(f'{type(error).__name__}: {error}')
                host = {}
            host_wall = time.time_ns()
            if args.run_id.startswith(('PD-V6-B2-V7A-', 'PD-V6-B2-V7B-')) and not errors and not host_limit_ok(args.run_id, host):
                marker = b1_abort_path(args.run_id, role)
                if not marker.exists():
                    with marker.open('x') as abort:
                        emit(abort, dict(run_id=args.run_id, role=role, host_bytes=host, host_wall_ns=host_wall))
            retries = []
            timings = []
            try:
                # Docker inventory shares this slot's budget. Each cgroup read
                # must finish before the following 1 Hz sample.
                # 已登记容器直接从 systemd scope 读取，避免退出时 Docker inspect 耗尽采样窗口。
                registered = use_available_floor(args.run_id)
                read_containers = b1_container_memory if registered else sample_containers
                source = run_dir if registered else args.run_id
                sampler_args = (source, due + SECOND - 50_000_000, retries)
                if read_containers is b1_container_memory:
                    containers = read_containers(*sampler_args, timings)
                else:
                    containers = read_containers(*sampler_args)
                if time.monotonic_ns() >= due + SECOND:
                    raise TimeoutError('Container attribution exceeded its 1 Hz slot')
            except (OSError, ValueError, subprocess.SubprocessError) as error:
                errors.append(f'Container inventory: {type(error).__name__}: {error}')
                containers = None
            record = dict(kind='sample', tick=tick, slot_wall_ns=args.start_wall_ns + tick*SECOND,
                          begin_wall_ns=begin_wall, end_wall_ns=time.time_ns(),
                          begin_monotonic_ns=begin_mono, end_monotonic_ns=time.monotonic_ns(),
                          host_wall_ns=host_wall, host_bytes=host, containers=containers, errors=errors,
                          container_attribution_retries=retries, delayed_cgroup_reads=timings)
            emit(stream, record)
            count += 1
            if (tick == 0 and clock_passes(clock, 2)
                    and not errors and not any('error' in c for c in containers)):
                pending = ready.with_suffix('.pending')
                with pending.open('x') as result:
                    emit(result, dict(run_id=args.run_id, role=role, pid=os.getpid(), trace=str(trace),
                                      start_wall_ns=args.start_wall_ns, first_sample_wall_ns=begin_wall))
                pending.rename(ready)
        emit(stream, dict(kind='stop', reason='signal' if stop else 'deadline', samples=count,
                          monotonic_ns=time.monotonic_ns(), clock=clock_receipt()))


def audited_node(args):
    with args.trace.open() as stream:
        start = json.loads(next(stream))
        lines = [json.loads(line) for line in stream]
    if not lines or start['kind'] != 'start' or start['period_ns'] != SECOND or lines[-1]['kind'] != 'stop':
        raise ValueError('Expected a closed one-second sampling trace')
    if NODES[start['hostname']][0] != start['role'] or lines[-1]['samples'] != len(lines)-1:
        raise ValueError('Trace identity or sample count is inconsistent')
    schema = start['schema']
    if schema not in (1, 2):
        raise ValueError('Unsupported memory ledger schema')
    fields = {'current_bytes', 'anon_bytes'}
    if schema == 2:
        fields.update(('file_bytes', 'shmem_bytes', 'anon_plus_shmem_bytes', 'file_minus_shmem_bytes'))
    begin, end = args.window_begin_wall_ns, args.window_end_wall_ns
    if not start['start_wall_ns'] <= begin < end:
        raise ValueError('Window needs to start after sampling begins and end after start')
    # The extra boundary tick accounts for collection scheduling near an integer second.
    first = max(0, (begin - start['start_wall_ns']) // SECOND - 1)
    last = (end - start['start_wall_ns'] + SECOND - 1) // SECOND + 1
    bracket = []
    used = []
    errors = []
    observed_services = set()
    for row in lines[:-1]:
        if row['kind'] != 'sample' or not first <= row['tick'] <= last:
            continue
        if row['slot_wall_ns'] != start['start_wall_ns'] + row['tick']*SECOND:
            raise ValueError('Sample slot does not match its trace epoch')
        host = row['host_bytes']
        valid_host = set(host) == set(HOST_FIELDS) and 0 <= host['MemAvailable'] <= host['MemTotal']
        if valid_host:
            bracket.append(row)
        if not begin <= row['host_wall_ns'] <= end:
            continue
        if row['errors'] or any('error' in c for c in row['containers'] or []):
            errors.append(row['tick'])
        for container in row['containers'] or []:
            if fields <= container.keys():
                if schema == 2 and (
                    container['anon_bytes'] + container['shmem_bytes'] != container['anon_plus_shmem_bytes']
                    or container['file_bytes'] - container['shmem_bytes'] != container['file_minus_shmem_bytes']
                ):
                    errors.append(row['tick'])
                observed_services.add(container['service'])
            elif schema == 2 and not container.get('exited'):
                errors.append(row['tick'])
        if valid_host:
            used.append((host['MemTotal'] - host['MemAvailable'], row))
    ticks = [row['tick'] for row in bracket]
    monotonic = all(a['host_wall_ns'] < b['host_wall_ns'] and
                    a['begin_monotonic_ns'] < b['begin_monotonic_ns']
                    for a, b in zip(bracket, bracket[1:]))
    complete = (ticks == list(range(first, last+1)) and monotonic and bracket[0]['host_wall_ns'] <= begin
                and bracket[-1]['host_wall_ns'] >= end and bool(used))
    capacity, peak = max(used, key=lambda pair: pair[0]) if used else (None, None)
    missing = sorted(set(args.require_service) - observed_services)
    jitter = max((abs(row['begin_wall_ns']-row['slot_wall_ns']) for row in bracket), default=None)
    clocks = (start['clock'], lines[-1]['clock'])
    synchronized = all(clock_passes(c, schema) for c in clocks)
    host_limit_passed = complete and all(host_limit_ok(start['run_id'], row['host_bytes']) for _, row in used)
    policy = dict(limit_bytes=LIMIT)
    if use_available_floor(start['run_id']):
        lowest = min((row for _, row in used), key=lambda row: row['host_bytes']['MemAvailable'], default=None)
        policy = dict(min_available_limit_bytes=B1_MIN_AVAILABLE,
                      min_available_bytes=lowest['host_bytes']['MemAvailable'] if lowest else None,
                      min_available_sample=lowest)
    attribution_complete = complete and not errors and not missing
    return dict(schema=schema, run_id=start['run_id'], role=start['role'], hostname=start['hostname'],
                trace=str(args.trace.resolve()), start_wall_ns=start['start_wall_ns'],
                window_begin_wall_ns=begin, window_end_wall_ns=end,
                window_complete=complete, expected_bracket_samples=last-first+1,
                valid_bracket_samples=len(bracket), in_window_samples=len(used),
                max_sample_slot_delta_ns=jitter, clock_start=start['clock'], clock_end=lines[-1]['clock'],
                host_peak_bytes=capacity, host_peak=peak, **policy,
                synchronized_start_end=synchronized, host_limit_passed=host_limit_passed,
                passed=host_limit_passed and attribution_complete and synchronized,
                attribution_complete=attribution_complete,
                attribution_error_ticks=errors, missing_services=missing,
                services_observed=sorted(observed_services))


def combined_audit(args):
    p = json.loads(args.prefill.read_text())
    d = json.loads(args.decode.read_text())
    keys = ('schema', 'run_id', 'start_wall_ns', 'window_begin_wall_ns', 'window_end_wall_ns')
    if use_available_floor(p['run_id']):
        limit_key, limit = 'min_available_limit_bytes', B1_MIN_AVAILABLE
    else:
        limit_key, limit = 'limit_bytes', LIMIT
    if (p['role'], p['hostname'], d['role'], d['hostname']) != ('P', '@@P_HOST@@', 'D', '@@D_HOST@@'):
        raise ValueError('Need both P/@@P_HOST@@ and D/@@D_HOST@@ receipts')
    if any(p[k] != d[k] for k in keys) or any(row.get(limit_key) != limit for row in (p, d)):
        raise ValueError('Node receipts have different run, window or limit')
    return dict(run_id=p['run_id'], passed=p['passed'] and d['passed'],
                attribution_complete=p['attribution_complete'] and d['attribution_complete'],
                prefill=p, decode=d)


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    commands = cli.add_subparsers(dest='command', required=True)
    commands.add_parser('clock')
    sampling = commands.add_parser('sample')
    sampling.add_argument('--run-id', required=True)
    sampling.add_argument('--start-wall-ns', type=int, required=True)
    sampling.add_argument('--max-seconds', type=int, required=True)
    audit = commands.add_parser('audit')
    audit.add_argument('--trace', type=Path, required=True)
    audit.add_argument('--window-begin-wall-ns', type=int, required=True)
    audit.add_argument('--window-end-wall-ns', type=int, required=True)
    audit.add_argument('--require-service', action='append', default=[])
    combo = commands.add_parser('combine')
    combo.add_argument('--prefill', type=Path, required=True)
    combo.add_argument('--decode', type=Path, required=True)
    args = cli.parse_args()
    if args.command == 'clock':
        report = clock_receipt()
        print(json.dumps(report, indent=2))
        raise SystemExit(0 if clock_passes(report, 2) else 1)
    if args.command == 'sample':
        if not RUN_ID.fullmatch(args.run_id):
            cli.error('Invalid run ID')
        sample(args)
    else:
        result = audited_node(args) if args.command == 'audit' else combined_audit(args)
        print(json.dumps(result, indent=2))
        raise SystemExit(0 if result['passed'] else 1)


if __name__ == '__main__':
    main()

