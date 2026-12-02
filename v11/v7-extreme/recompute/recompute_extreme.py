"""Recompute EXT comparisons from frozen results and raw stage endpoints."""
from argparse import ArgumentParser
import csv
from math import isfinite
from pathlib import Path
from shlex import quote
from statistics import median
import subprocess

from preflight import digest, read, save
from tiers import SEQUENCE, SPEC_SHA256, TIERS, tier

ROLES = {'P': 'qjhs003', 'D': 'qjhs002'}
MEMORY_ROLES = {'P': 'prefill', 'D': 'decode'}
GIB = 1 << 30
HISTORY_COMMIT = '3dbf87f372df7c7cf997d583db0fd556edb7f445'
HISTORY_SOURCE = f'https://github.com/BoyJiang2/serverlessllm/blob/{HISTORY_COMMIT}/v11/v7-nvme/segments.csv'
HISTORY_CSV_SHA256 = 'b7da596b56341550c07fb06e8e77b409bd1dd42a6e238f95a3c77b638111407d'


def table(path, rows):
    fields = list(dict.fromkeys(key for row in rows for key in row))
    with path.open('x', encoding='utf-8', newline='') as stream:
        writer = csv.DictWriter(stream, fields)
        writer.writeheader()
        writer.writerows(rows)


def ref(path, role='P'):
    return dict(host=ROLES[role], path=str(path), bytes=path.stat().st_size, sha256=digest(path))


def decode_ref(path):
    source = quote(str(path))
    cmd = ['ssh', '-o', 'BatchMode=yes', '172.31.0.4']
    size = int(subprocess.check_output(cmd + [f'stat -c %s -- {source}'], timeout=20))
    sha = subprocess.check_output(cmd + [f'sha256sum -- {source}'], timeout=30).split()[0].decode()
    return dict(host='qjhs002', path=str(path), bytes=size, sha256=sha)


def unpack_one(accepted_path, case_base, group, cold_model=None):
    accepted = read(accepted_path)
    result_path = Path(accepted['path'])
    if digest(result_path) != accepted['sha256']:
        raise ValueError(f'result changed after acceptance: {result_path}')
    result = read(result_path)
    config = result['extreme_tier']
    run = result['run_id']
    root = result_path.parent
    expected_tier = tier(group, config['adjustments'])
    codes = cold_model or SEQUENCE
    if (run != root.name or run != accepted['run_id'] or accepted['passed'] is not True or result['passed'] is not True
            or not run.startswith(expected_tier['run_prefix']) or result['baseline'] != expected_tier['baseline']
            or result['sequence'] != 'EXT'
            or ''.join(s['model'] for s in result['segments']) != codes
            or config.get('cold_start_model') != cold_model
            or any(config.get(key) != value for key, value in expected_tier.items())):
        raise ValueError(f'{run} is outside the frozen EXT series')
    case = case_base/'attempts'/run
    memory, release = result['memory'], result['release']
    if (read(root/'release-both.json') != release or read(root/'memory-both.json') != memory
            or read(case/'terminal.json') != accepted or release['handoff_eligible'] is not True
            or release['passed'] is not True or memory['passed'] is not True
            or release['run_id'] != run or memory['run_id'] != run or set(release['nodes']) != set(ROLES)):
        raise ValueError(f'{run} result does not match its released, measured terminal witnesses')
    b1 = result['baseline']=='B1'
    disk = root/'disk-ledger.json' if b1 else case/'b2-disk-readback.json'
    ledger = read(disk)
    if b1:
        if result['disk_ledger'] != dict(path=disk.name, sha256=digest(disk)):
            raise ValueError(f'{run} disk ledger digest changed')
    elif (ledger['run_id'], ledger['result_sha256']) != (run, accepted['sha256']):
        raise ValueError(f'{run} disk ledger is for a different B2 result')
    role_ledger = ledger if b1 else ledger['roles']
    raw = {'result': ref(result_path), 'terminal': ref(case/'terminal.json'), 'accepted': ref(accepted_path),
           'release': ref(root/'release-both.json'), 'memory_summary': ref(root/'memory-both.json'),
           'disk': ref(disk),
           'lmcache_pin': ref(root/'lmcache/physical-pin.json'),
           'lmcache_resident': ref(root/'lmcache/numa-pool-pages.json'),
           'services_setup_clock': ref(root/'services-setup-clock.json'),
           'services_start': ref(root/'services-start.json'),
           'plans': {}, 'release_traces': {}, 'memory_audits': {}, 'segments': []}
    setup = read(root/'services-setup-clock.json')
    if setup['clock'] != 'CLOCK_MONOTONIC' or setup['role'] != 'P' or not setup['begin_ns'] < setup['end_ns']:
        raise ValueError(f'{run} has no valid dual-host sidecar setup interval')
    checkpoints = {}
    for role, node in MEMORY_ROLES.items():
        audit = root/f'memory-{role}-audit.json'
        plan = root/f'plan-{role}.json'
        trace = Path(memory[node]['trace'])
        released = Path(release['nodes'][role]['trace'])
        if (read(audit) != memory[node] or not memory[node]['window_complete']
                or memory[node]['min_available_bytes'] < 50 * GIB
                or trace.name != f'memory-{role}-1s.jsonl' or trace.parent.name != run
                or released.name != f'release-{role}.txt' or released.parent.name != run
                or role_ledger[role]['inputs'] != [dict(run_id=run, plan_sha256=digest(plan))]):
            raise ValueError(f'{run}/{role} audit or disk ledger does not match original files')
        file_ref = ref if role=='P' else decode_ref
        raw[f'memory_1hz_{role}'] = file_ref(trace)
        raw['memory_audits'][role] = ref(audit)
        raw['plans'][role] = ref(plan)
        checkpoints[role] = {code: spec['checkpoint'] for code, spec in read(plan)['workers'].items()}
        raw['release_traces'][role] = file_ref(released)
        if raw['release_traces'][role]['sha256'] != release['nodes'][role]['trace_sha256']:
            raise ValueError(f'{run}/{role} release trace digest changed')
    lines, standby, recovery = [], [], []
    for index, row in enumerate(result['segments']):
        code, old = row['model'], row['old_model']
        step = root/f'{index:02d}-{code}'
        identity = dict(group=config['group'], tier=config['name'], run_id=run, segment=index+1, model=code,
                        old_model=old, action=row['action'])
        if (read(step/'segment-result.json') != row or row['step'] != index
                or old != (codes[index-1] if index else None)):
            raise ValueError(f'{run}/{index} segment receipt disagrees with the result')
        activate, probe = read(step/'transition/activation.json'), read(step/'probe/probe.json')
        before, after = read(step/'target-before.json'), read(step/'target-after-response.json')
        sleep = read(step/'extreme-standby.json')
        cold = read(step/'cold-admission.json') if row['action']=='load_safetensors_cold' else {}
        if cold and (cold['status'] != 'pass' or cold['condition'] != 'cold' or any(
                (cold[role]['run_id'], cold[role]['segment']) != (run, index+1) or
                not 0 <= cold[role]['resident_ratio'] < .01 for role in ROLES)):
            raise ValueError(f'{run}/{index} cold admission does not match the segment')
        t0, t1, target, ready, finish = (activate['dispatch_ns'], activate['router_drained_ns'],
                                        activate['target_begin_ns'], activate['route_ready_ns'],
                                        probe['response_monotonic_ns'])
        wait, timing, proof = activate['release_wait_ns'], row['timing'], row['formal_evidence']
        if (not t0 <= t1 <= sleep['begin_monotonic_ns'] <= sleep['end_monotonic_ns'] <= target
                <= ready <= probe['request_monotonic_ns'] <= finish
                or (activate['target'], activate['previous'], activate['mode']) != (code, old, row['action'])
                or (probe['gold'], probe['request_id'], probe['response_id'])
                != (row['gold'], proof['request_id'], proof['response_id'])
                or timing['total_s'] != (finish-t0)/1e9
                or timing['old_gpu_release_gate_s'] != wait/1e9
                or timing['net_s'] != timing['total_s']-timing['release_wait_s']):
            raise ValueError(f'{run}/{index}: inconsistent P-monotonic endpoints')
        elapsed = (finish-target)/1e9
        record = dict(identity, gold=row['gold'], **row['formal_evidence'], **row['timing'], target_begin_ns=target,
                      first_correct_ns=finish, recovery_s=elapsed, controller_snapshot_s=(sleep['end_monotonic_ns']-sleep['begin_monotonic_ns'])/1e9,
                      kimi_first_store_load=b1 and index==3)
        for role in ROLES:
            cache = before[role].get('weight_pages')
            sample = before[role]['standby']
            host = sample['host_bytes']
            used = [r for r in sample['containers'] if not r.get('exited')]
            if len(sample['live_models']) != sleep['live_workers']:
                raise ValueError(f'{run}/{index}/{role} standby Worker count differs')
            standby.append(dict(identity, role=role, host_used_bytes=host['MemTotal']-host['MemAvailable'],
                                mem_available_bytes=host['MemAvailable'], active_file_bytes=host['Active(file)'],
                                inactive_file_bytes=host['Inactive(file)'], hbm_mib=sum(sample['hbm_by_gpu_mib'].values()),
                                live_workers=len(sample['live_models']), sleeping_workers=sleep['sleeping_workers'],
                                begin_monotonic_ns=sample['monotonic_begin_ns'], end_monotonic_ns=sample['monotonic_end_ns'],
                                **{service.replace('-','_')+f'_{key}':sum(c[key] for c in used if c['service']==service)
                                   for service in ('lmcache','store','worker-K','worker-G','worker-D')
                                   for key in ('current_bytes','anon_plus_shmem_bytes','file_minus_shmem_bytes')}))
            record.update({f'{role}_before_target_resident_ratio': cache['resident_ratio'] if cache else None,
                           f'{role}_before_target_residency_kind': cache['kind'] if cache else None,
                           f'{role}_cold_admission_ratio': (cold.get(role) or {}).get('resident_ratio'),
                           f'{role}_jit_before_bytes': before[role]['jit']['total_bytes'],
                           f'{role}_jit_after_response_bytes': after[role]['jit']['total_bytes']})
            trace = (row.get('store') or {}).get(role)
            for key in ('cache_state','hit_bytes','file_read_bytes','paths','hit_paths','missed_paths'):
                record[f'{role}_store_{key}'] = trace[key] if trace else None
            recovery.append(dict(identity, role=role, target_begin_ns=target, first_correct_ns=finish,
                                 recovery_s=elapsed, target_to_route_ready_s=(ready-target)/1e9,
                                 route_ready_to_correct_s=(finish-ready)/1e9, **row['role_stage_timing'][role]))
        lines.append(record)
        files = ['segment-result.json', 'transition/activation.json', 'probe/probe.json', 'target-before.json',
                 'target-after-response.json', 'extreme-standby.json', 'request-route.json', 'host-kv.json',
                 'decode-read-ranks.json', 'decode-read-native.log']
        if cold:
            files.extend(['cold-admission.json', 'transition/target-start.json'])
        if index:
            files.append('cross-model-namespace.json')
        if index >= 3:
            files.append('v7-prefix-return.json')
        raw['segments'].append(dict(segment=index+1, **{key:ref(step/key) for key in files}))
    return dict(tier=config, release_s=result['release']['common_zero_seconds'],
                release_nodes=result['release']['nodes'], acceptance=result['extreme_acceptance'],
                minimum_gib={r:memory[node]['min_available_bytes']/GIB for r, node in MEMORY_ROLES.items()},
                sampling={r: {key: memory[node][key] for key in ('expected_bracket_samples','valid_bracket_samples',
                            'window_complete','host_limit_passed','attribution_complete')}
                          for r, node in MEMORY_ROLES.items()},
                lmcache_mode=result['memory']['host_kv_pin_mode'],
                lmcache_resident_bytes=result['memory']['host_kv_resident_bytes'],
                lmcache_pinned_bytes=result['memory']['host_kv_registered_pinned_bytes'],
                pool_setup_wall_s=(setup['end_ns']-setup['begin_ns'])/1e9,
                pool_ids={'lmcache': result['host_kv_pool_container_id'], **result.get('store_pool_container_ids', {})},
                checkpoints=checkpoints,
                raw=raw), lines, standby, recovery


def operator_stop(attempt, result_path, result):
    marker_path = attempt/'operator-stop.json'
    if not marker_path.is_file():
        return None
    marker = read(marker_path)
    original = result_path.parent/'release-both.json'
    supplemental = attempt/'operator-stop-release/release-both.json'
    files = {'result': result_path, 'original_release': original}
    if 'supplemental_release' in marker:
        files['supplemental_release'] = supplemental
    if 'services_stop' in marker:
        files['services_stop'] = result_path.parent/'cleanup/services-stop.json'
    refs = {key: ref(path) for key, path in files.items()}
    released = read(files.get('supplemental_release', original))
    if (marker['run_id'] != result['run_id']
            or marker['reason'] not in {'user_requested_stop_until_tomorrow', 'user_requested_stop'}
            or marker['qualified_segments'] != len(result['segments'])
            or not any(error.startswith('KeyboardInterrupt:') for error in result['errors'])
            or any(marker[key] != {name: info[name] for name in ('path', 'bytes', 'sha256')}
                   for key, info in refs.items())
            or read(original) != result['release'] or released['run_id'] != result['run_id']
            or released['handoff_eligible'] is not True or released['common_zero_seconds'] < 60):
        raise ValueError(f'operator stop differs from original run evidence: {marker_path}')
    return dict(marker=ref(marker_path), **refs)


def failed_rounds(receipts):
    failures = {group: [] for group in TIERS}
    for path in sorted((receipts/'attempts').glob('*/terminal.json')):
        terminal = read(path)
        if terminal['passed'] is not False:
            continue
        result_path = Path(terminal['path'])
        if digest(result_path) != terminal['sha256']:
            raise ValueError(f'failure changed after capture: {result_path}')
        row = read(result_path)
        lock = row['extreme_tier']
        run, group = row['run_id'], lock['group']
        if (row['passed'] is not False or lock['spec_sha256'] != SPEC_SHA256
                or terminal['run_id'] != run or path.parent.name != run or result_path.parent.name != run):
            raise ValueError(f'invalid failed EXT round: {result_path}')
        incident = path.with_name('memory-incident.json')
        memory = row.get('memory') or {}
        stopped = operator_stop(path.parent, result_path, row)
        notes = ['用户中止'] if stopped else []
        events = {role: [] for role in ROLES}
        missing = []
        for role, node in MEMORY_ROLES.items():
            audit = memory.get(node) or {}
            audit = audit.get('node_receipt') or audit
            sample = audit.get('min_available_sample') or {}
            available = sample.get('host_bytes', {}).get('MemAvailable')
            if type(available) is int and 0 <= available < 50 * GIB:
                events[role].append('memavailable_below_50_gib')
            if audit.get('window_complete') is not True:
                missing.append(role)
        if incident.is_file():
            witness = read(incident)
            if ((witness['run_id'], witness['group'], witness['result_sha256']) != (run, group, terminal['sha256'])
                    or set(witness['roles']) != set(ROLES)):
                raise ValueError(f'memory incident does not match failed round: {incident}')
            for role, detail in witness['roles'].items():
                if detail['below_floor'] and 'memavailable_below_50_gib' not in events[role]:
                    events[role].append('memavailable_below_50_gib')
                if detail['oom_state_files']:
                    events[role].append('oom')
        if any(events.values()):
            notes.append('实测内存触线或 OOM')
        if missing:
            notes.append('1 Hz 窗口未验收（' + '/'.join(missing) + '）')
        observer = [file for file in sorted(result_path.parent.glob('*/target-before-*.stderr'))
                    if 'mincore visibility denied' in file.read_text(encoding='utf-8', errors='replace')]
        if observer:
            notes.append('权重页驻留观测权限')
        wake_timeouts = []
        for restore in sorted(result_path.parent.glob('*/transition/target/restore-*.json')):
            status = read(restore)
            if status.get('ok') is False and status.get('error', '').startswith('TimeoutError:'):
                wake_timeouts.append(ref(restore))
        if wake_timeouts:
            notes.append('原 Worker 唤醒超时')
        stop_diagnostics = path.parent/'store-stop-diagnostics/index.json'
        if stop_diagnostics.is_file():
            diagnostic = read(stop_diagnostics)
            if (diagnostic['run_id'], diagnostic['terminal_sha256']) != (run, terminal['sha256']):
                raise ValueError(f'Store stop diagnostics do not match failed round: {stop_diagnostics}')
            for pair in diagnostic['files'].values():
                for item in pair.values():
                    evidence = ref(Path(item['path']))
                    if any(evidence[key] != item[key] for key in ('bytes', 'sha256')):
                        raise ValueError(f'Store stop diagnostic changed: {item["path"]}')
            notes.append('Store 容器退出事件超时')
        failures[group].append(dict(run_id=run, tier=lock, errors=row['errors'],
                                    cause='、'.join(notes) or '运行或验收失败', memory_events=events,
                                    memory_windows_not_verified=missing, observation_errors=[ref(file) for file in observer],
                                    operator_stop=stopped,
                                    wake_timeout_evidence=wake_timeouts,
                                    store_stop_diagnostics=ref(stop_diagnostics) if stop_diagnostics.is_file() else None,
                                    evidence=ref(result_path), memory_incident=ref(incident) if incident.is_file() else None))
    return failures


def triple(tier):
    return f"{tier['store']['P']:,} / {tier['store']['D']:,} / {tier['host_kv']['P']:,}"


def last_memory_failure(failures):
    return next((row for row in reversed(failures)
                 if not row.get('operator_stop') and any(row['memory_events'].values())), None)


def last_failure(failures):
    return next((row for row in reversed(failures) if not row.get('operator_stop')), None)


def missing_measurements(rows, stages):
    missing = []
    for row in rows:
        for role in ROLES:
            keys = ['jit_before_bytes', 'jit_after_response_bytes']
            if row['action']=='load_safetensors_cold':
                keys.append('cold_admission_ratio')
            if row['segment'] > 1:
                keys.append('before_target_resident_ratio')
            for key in keys:
                if row[f'{role}_{key}'] is None:
                    missing.append(dict(segment=row['segment'], role=role, metric=key))
    for stage in stages:
        keys = ['weights_s', 'gpu_kv_alloc_s']
        if stage['action']=='wake_checkpoint_same_worker':
            keys.append('checkpoint_reload_s')
        for key in keys:
            if stage.get(key) is None:
                missing.append(dict(segment=stage['segment'], role=stage['role'], metric=key))
    return missing


def failure_cell(row):
    return f"{triple(row['tier'])} · {row['run_id']} · {row['cause']}" if row else '—'


def historical_ranges(path):
    index_path = path.with_name('evidence-index.json')
    index = read(index_path)
    source = ref(path)
    witness = index['derived_artifacts']['segments.csv']
    if (source['sha256'] != HISTORY_CSV_SHA256 or index['schema'] != '1p1d-v7-nvme-series' or index['host_kv_capacity_gib'] != 813
            or index['passed'] is not True or any(source[key] != witness[key] for key in ('bytes', 'sha256'))):
        raise ValueError('historical CSV must match the released 813 GiB local-NVMe evidence index')
    expected_runs = {(row['baseline'], row['stage']):row['run_id'] for row in index['runs']}
    by_baseline = {name: [] for name in ('B1', 'B2')}
    required = {(name, seq, i) for name in by_baseline for seq in ('S1', 'S2', 'S3') for i in range(7)}
    with path.open(encoding='utf-8-sig', newline='') as stream:
        for row in csv.DictReader(stream):
            name, seq, i = row['baseline'], row['sequence'], int(row['segment'])
            total, net = float(row['total_s']), float(row['net_s'])
            key = (name, seq, i)
            if (key not in required or row['run_id'] != expected_runs.get((name, seq))
                    or not isfinite(total) or not 0 < net <= total):
                raise ValueError('unexpected row in historical local-NVMe series: ' + str(key))
            required.remove(key)
            if i:
                by_baseline[name].append((total, net))
    if required:
        raise ValueError('historical local-NVMe series is missing formal rows')
    ranges = {}
    for name, timings in by_baseline.items():
        totals, nets = zip(*timings, strict=True)
        ranges[name] = dict(n=len(timings), total_s=[min(totals), max(totals)], net_s=[min(nets), max(nets)])
    return dict(commit=HISTORY_COMMIT, url=HISTORY_SOURCE, segments=source, index=ref(index_path), ranges=ranges)


def markdown_table(headers, data):
    return ['| ' + ' | '.join(headers) + ' |', '| ' + ' | '.join(['---']*len(headers)) + ' |',
            *('| ' + ' | '.join(map(str, row)) + ' |' for row in data)]


def independent_starts(receipts, runs, segments, recovery):
    folder = receipts/'cold-starts'
    extra, rows, attempts = {}, [], {}
    pool_ids = {cid for run in runs.values() for cid in run['pool_ids'].values()}
    for group, main in runs.items():
        for model in ('K','G','D'):
            name = f'{group}-{model}'
            witness = folder/f'accepted-{name}.json'
            trial, row, timing = main, None, []
            if model == 'K':
                row, = (r for r in segments if r['group']==group and r['segment']==1)
                timing = [r for r in recovery if r['group']==group and r['segment']==1]
            elif witness.is_file():
                trial, found, _, timing = unpack_one(witness, folder, group, cold_model=model)
                row, = found
                pinned = trial['tier']
                if (pinned['main_run_id'] != Path(main['raw']['result']['path']).parent.name
                        or pinned['host_kv'] != main['tier']['host_kv'] or pinned['store'] != main['tier']['store']
                        or any(cid in pool_ids for cid in trial['pool_ids'].values())
                        or row['action'] != 'load_safetensors_cold' or row['old_model'] is not None
                        or row['host_hit_tokens'] != 0 or row['d_local_cache_tokens'] != 0
                        or row['d_computed_tokens'] != 0 or row['rdma_bytes'] <= 0
                        or row['gold'] not in ('exact','semantic')):
                    raise ValueError(f'{name} is not an independent cold first start at the accepted capacity')
                pool_ids.update(trial['pool_ids'].values())
                extra[name] = trial
            identity = dict(group=group, tier=main['tier']['name'], model=model,
                            store_P_gib=main['tier']['store']['P'], store_D_gib=main['tier']['store']['D'],
                            host_KV_P_gib=main['tier']['host_kv']['P'], host_KV_D_gib=main['tier']['host_kv']['D'])
            if row is None:
                rows.append(dict(identity, status='not_measured'))
                continue
            stages = {r['role']: r for r in timing}
            if set(stages) != set(ROLES) or any(
                not isfinite(stages[role].get(key) or 0) or stages[role].get(key) is None
                for role in ROLES for key in ('weights_s','gpu_kv_alloc_s','worker_start_to_ready_s')
            ) or any(not 0 <= row[f'{role}_cold_admission_ratio'] < .01 for role in ROLES):
                raise ValueError(f'{name} missing complete P/D cold-start timing evidence')
            rows.append(dict(identity, status='passed', run_id=row['run_id'],
                             **{f'{role}_checkpoint': trial['checkpoints'][role][model] for role in ROLES},
                             pool_setup_wall_s=trial['pool_setup_wall_s'], lmcache_mode=trial['lmcache_mode'],
                             lmcache_resident_P_bytes=trial['lmcache_resident_bytes']['P'],
                             lmcache_pinned_P_bytes=trial['lmcache_pinned_bytes']['P'],
                             v4_P_mq_timeout_s=trial['tier'].get('v4_mq_timeout_s',300) if model=='D' else None,
                             v4_P_fd_timeout_s=trial['tier'].get('v4_fd_retry',{}).get('timeout_s',2) if model=='D' else None,
                             store_cleanup_grace_s=trial['tier'].get('store_cleanup_grace_s'),
                             minimum_P_gib=trial['minimum_gib']['P'], minimum_D_gib=trial['minimum_gib']['D'],
                             release_s=trial['release_s'],
                             **{key: row[key] for key in ('P_cold_admission_ratio','D_cold_admission_ratio','total_s',
                                     'net_s','route_ready_s','serve_to_correct_response_s','gold','rdma_bytes',
                                     'd_local_cache_tokens','d_computed_tokens','host_hit_tokens',
                                     'P_jit_before_bytes','D_jit_before_bytes',
                                     'P_jit_after_response_bytes','D_jit_after_response_bytes')},
                             **{f'{role}_{key}': val for role, sample in trial['sampling'].items()
                                for key, val in sample.items()},
                             **{f'{role}_{key}': stages[role][key] for role in ROLES for key in
                                ('weights_s','gpu_kv_alloc_s','worker_start_to_ready_s')}))
    for path in sorted((folder/'attempts').glob('*/terminal.json')):
        witness = read(path)
        if witness['passed'] is not False:
            continue
        source = Path(witness['path'])
        result = read(source)
        if digest(source) != witness['sha256'] or result['run_id'] != path.parent.name:
            raise ValueError('cold-start failure changed after capture')
        config = result['extreme_tier']
        model = config['cold_start_model']
        key = f"{config['group']}-{model}"
        root = source.parent
        logs = {label: ref(root/name) for label, name in (
            ('lmcache', 'sidecars/lmcache.log'), ('worker_P', f'{model}/output/00/worker.log'),
            ('start_P', f'00-{model}/start-P.stderr'), ('release', 'release-both.json'),
            ('services_stop', 'cleanup/services-stop.json'), ('memory_summary', 'memory-both.json'))
            if (root/name).is_file()}
        sampling = {}
        for role, node in MEMORY_ROLES.items():
            summary = (result.get('memory') or {}).get(node) or {}
            summary = summary.get('node_receipt') or summary
            sampling[role] = {key: summary[key] for key in ('min_available_bytes','window_complete',
                'expected_bracket_samples','valid_bracket_samples','attribution_error_ticks') if key in summary}
            if summary.get('trace'):
                read_trace = ref if role=='P' else decode_ref
                logs[f'memory_1hz_{role}'] = read_trace(Path(summary['trace']))
        attempts.setdefault(key, []).append(dict(run_id=result['run_id'], errors=result['errors'],
                                                  result=ref(source), terminal=ref(path), logs=logs, sampling=sampling))
    for path in sorted((receipts/'controllers').glob('*/exit.json')):
        exit_row = read(path)
        if exit_row.get('returned') is not False:
            continue
        booking = path.with_name('booking-api-readback.json')
        snapshot = read(booking)
        model = snapshot.get('cold_start_model')
        if model not in ('G','D'):
            continue
        run_id = snapshot['run_id']
        group = run_id.split('-')[5]
        if group not in runs or exit_row['run_id'] != run_id or path.parent.name != run_id:
            raise ValueError('cold-start controller receipt has a different identity')
        attempts.setdefault(f'{group}-{model}', []).append(dict(run_id=run_id, errors=[exit_row['error']],
                                                               controller_exit=ref(path), booking=ref(booking)))
    for failures in attempts.values():
        failures.sort(key=lambda row: row['run_id'])
    for row in rows:
        if row['status']=='not_measured' and (failures := attempts.get(f"{row['group']}-{row['model']}")):
            row.update(status='failed', run_id=failures[-1]['run_id'])
    return rows, extra, attempts


def report(runs, failures, segments, paired, history=None, starts=()):
    model = {'K':'Kimi', 'D':'V4', 'G':'GLM'}
    result = ['# 1P+1D 宿主机内存池极端档位', '',
              'qjhs003 运行 Prefill 和 Router，qjhs002 运行 Decode，两机各 8 张 H20。',
              '五组各完成一次独立运行，统一使用 Kimi → V4 → GLM → Kimi → GLM → V4 → Kimi。',
              '以下差值为同序列、同段位的单次观测。历史 813 GiB S1–S3 只作参考范围。', '',
              '## 五组验收与通过容量', '']
    result.extend(markdown_table(
        ('档位', '本次最高通过 P Store / D Store / P KV（GiB）', '最近失败容量、run ID 与原因',
         '最近实测内存失败档位',
         'LMCache 模式', '驻留 / 锁页（GiB）', '最低 MemAvailable P / D（GiB）', '双机归零（秒）'),
        ((run['tier']['name'], triple(run['tier']),
          failure_cell(last_failure(failures[group])), failure_cell(last_memory_failure(failures[group])),
          run['lmcache_mode'], f"{run['lmcache_resident_bytes']['P']/GIB:.1f} / {run['lmcache_pinned_bytes']['P']/GIB:.1f}",
          ' / '.join(f'{run["minimum_gib"][role]:.2f}' for role in ROLES), f"{run['release_s']:.2f}")
         for group, run in runs.items())))
    changed_modes = [f"{runs[large]['tier']['name']} 与 {runs[small]['tier']['name']}"
                     for small, large in [('01', '02'), ('04', '05')]
                     if runs[small]['lmcache_mode'] != runs[large]['lmcache_mode']]
    if changed_modes:
        result.extend(['', '、'.join(changed_modes) + '同时改变了 Host KV 池容量与锁页模式。'
                       '对应耗时与驻留差值反映这两项变化的组合。'])
    result.extend(['', '每组 7/7 金标、6/6 跨模型旧 KV 零命中及 4/4 同模型回访实读 512 token。'
                   '回访在同一请求上核对 P→D 实传，D 本地命中和重算均为 0。',
                   '逐组缺测位置见清场回执。JIT 字节为目录快照，原生 JIT 命中率未统一采集。'])
    if starts:
        model_full = {'K':'Kimi-K2.6', 'G':'GLM-5.3', 'D':'DeepSeek-V4-Pro'}
        measured = [row for row in starts if row['status']=='passed' and row['model']!='K']
        core = sum(row['group'] in ('01','03','05') for row in measured)

        def pair(row, p, d, fmt='.3f'):
            return f"{row[p]:{fmt}} / {row[d]:{fmt}}" if row['status']=='passed' else '—'

        result.extend(['', '## 三模型独立首启对照表', '',
                       f'核心三档 GLM/V4 补测通过 {core}/6，全五档通过 {len(measured)}/10。',
                       'Kimi 来自各组主序列首段。GLM 与 V4 各自从冷页 SafeTensors 首启，单独启停同容量池。'
                       '本表的 GLM 与 V4 补测均在六次计分切换之外。',
                       '建池墙钟为控制器并行启动 P/D sidecar 至两端全部就绪。'
                       'P/D 就绪分别以各自 Worker 启动为起点，路由就绪和可服务到正确响应采用控制器同一单调时钟。'
                       '通过项的金标与跨机实传已验收，D 本地命中和重算均为 0。', ''])
        result.extend(markdown_table(
            ('组别', '模型', '来源 run ID', 'P Store / D Store / P KV（GiB）', 'P / D 冷页驻留',
             '建池（秒）', 'T_total / T_net（秒）', '权重 P / D（秒）', 'GPU KV 分配 P / D（秒）',
             'Worker 就绪 P / D（秒）', '路由就绪 / 到正确响应（秒）', 'LMCache 模式'), (
            (r['tier'], model_full[r['model']], r.get('run_id', '未采集') + ('（失败）' if r['status']=='failed' else ''),
             f"{r['store_P_gib']} / {r['store_D_gib']} / {r['host_KV_P_gib']}",
             pair(r,'P_cold_admission_ratio','D_cold_admission_ratio','.3%'),
             f"{r['pool_setup_wall_s']:.3f}" if r['status']=='passed' else '—',
             pair(r,'total_s','net_s'), pair(r,'P_weights_s','D_weights_s'), pair(r,'P_gpu_kv_alloc_s','D_gpu_kv_alloc_s'),
             pair(r,'P_worker_start_to_ready_s','D_worker_start_to_ready_s'),
             pair(r,'route_ready_s','serve_to_correct_response_s'), r.get('lmcache_mode','—')) for r in starts)))
        result.extend(['', 'V4 的 D 端实际使用主序列的本地权重目录 `/data/brick3/models/DeepSeek-V4-Pro`。'
                       '两端权重实路径和 V4 P 端 LMCache MQ、FD 握手等待上限逐次写入 CSV。'
                       '持久 JIT 与原始挂载证据见运行索引。', '',
                       '[首启逐次数据与金标、传输、内存回执字段](independent-cold-starts.csv)'])
    result.extend(['', '## 813 GiB 历史参考', '',
                   '历史样本来自全本地 NVMe 的 S1–S3，统计只覆盖每条序列的六次切换。'
                   '历史范围单列，EXT 的配对计算只纳入本次五组。'])
    if history:
        result.extend(['', *markdown_table(('基线', '切换 n', 'T_total 范围（秒）', 'T_net 范围（秒）'),
            ((name, stats['n'], *(f"{low:.3f}–{high:.3f}" for low, high in (stats['total_s'], stats['net_s'])))
             for name, stats in history['ranges'].items()))])
    else:
        result.extend(['', '本次重算未载入这份历史逐段 CSV，范围缺测。'])
    result.extend(['', f'[历史 813 GiB 固定逐段证据]({HISTORY_SOURCE})', '', '## 同段位切换差值', '',
                   '`T_total` 从派发到首个正确完整响应。`T_net` 扣除已证实阻塞启动的人为观察等待，保留恢复所需的资源释放时间。'
                   '纯恢复从 `target_begin_ns` 计到 `first_correct_ns`。'
                   '目标启动前的只读驻留及待机取样计入墙钟，纯恢复在取样完成后开始。'
                   'SafeTensors 冷启的纯恢复跨度仍包含该次冷页驱逐与准入检查。', ''])
    result.extend(markdown_table(('配对', '段', '切换', 'Δ T_total（秒）', 'Δ T_net（秒）', 'Δ 纯恢复（秒）'),
        ((f"{runs[r['trial']]['tier']['name']} − {runs[r['reference']]['tier']['name']}", r['segment'],
          f"{model[r['old_model']]} → {model[r['model']]}",
          *(f"{r[key]:+.3f}" for key in ('delta_total_s', 'delta_net_s', 'delta_recovery_s'))) for r in paired)))
    result.extend(['', '## B1 Store 命中与读取', '',
                   '第 4 段 GLM → Kimi 是本轮第一次从 Store 加载 Kimi，也是 Kimi 的 Host KV 回访。', ''])
    for group in ('01','02','03'):
        data = [r for r in segments if r['group']==group and r['segment']>1]
        state = {'full_hit':'全命中','partial_hit':'部分命中','full_miss':'全未命中'}
        result.extend([f"### {runs[group]['tier']['name']}", ''])
        result.extend(markdown_table(('段', '切换', 'T_total（秒）', 'P 状态 · 命中 / 读入（GiB）', 'D 状态 · 命中 / 读入（GiB）'),
                      ((r['segment'], f"{model[r['old_model']]} → {model[r['model']]}", f"{r['total_s']:.3f}",
                        *(f"{state[r[f'{p}_store_cache_state']]} · {r[f'{p}_store_hit_bytes']/GIB:.2f} / {r[f'{p}_store_file_read_bytes']/GIB:.2f}"
                          for p in ROLES)) for r in data)))
        result.append('')
    result.extend(['## B2 回访的权重页驻留与唤醒', ''])
    small, large = ([r for r in segments if r['group']==g and r['segment']>=4] for g in ('04','05'))
    pairs = list(zip(small,large,strict=True))
    def percent(value):
        return '缺测' if value is None else f'{value:.2%}'

    result.extend(markdown_table(('段', '模型', 'P 驻留 %（小池 / 大池）', 'D 驻留 %（小池 / 大池）', '纯恢复（小池 / 大池，秒）'),
        ((a['segment'],model[a['model']],
          *(f"{percent(a[f'{p}_before_target_resident_ratio'])} / {percent(b[f'{p}_before_target_resident_ratio'])}" for p in ROLES),
          f"{a['recovery_s']:.3f} / {b['recovery_s']:.3f}") for a,b in pairs)))
    key = 'P_before_target_resident_ratio'
    differences = [b[key]-a[key] for a,b in pairs if a[key] is not None and b[key] is not None]
    elapsed = [b['recovery_s']-a['recovery_s'] for a,b in pairs]
    residue = (
        f"P 端 {len(differences)}/{len(pairs)} 个回访位置有配对驻留数据，"
        f"其中 {sum(d<0 for d in differences)} 个下降，差值中位数为 {100*median(differences):+.2f} 个百分点。"
        if differences else 'P 端回访权重页驻留缺少可配对样本。'
    )
    result.extend(['', f"{residue}纯恢复差值中位数为 {median(elapsed):+.3f} 秒（n={len(elapsed)}）。"
                   '这些差异描述本次运行。', '',
                   '[逐段 CSV](segments.csv) · [待机驻留](pre-launch-standby.csv) · [恢复拆解](recovery-breakdown.csv) · '
                   '[同段配对](paired-comparisons.csv) · [原始证据与磁盘、JIT 账本索引](evidence-index.json)', ''])
    return '\n'.join(result)


def main():
    parser = ArgumentParser(description=__doc__)
    parser.add_argument('receipts', type=Path)
    parser.add_argument('output', type=Path)
    parser.add_argument('--history-segments', type=Path, help='published 813 GiB rows beside their evidence-index.json')
    args = parser.parse_args()
    args.receipts = args.receipts.resolve(strict=True)
    runs, segments, snapshots, recovery = {}, [], [], []
    for group in TIERS:
        run, rows, standby, stages = unpack_one(args.receipts/f'accepted-{group}.json', args.receipts, group)
        run['missing_measurements'] = missing_measurements(rows, stages)
        runs[group] = run
        segments.extend(rows)
        snapshots.extend(standby)
        recovery.extend(stages)
    paired = []
    for trial, reference in (('02','01'),('03','01'),('05','04')):
        a = [r for r in segments if r['group']==trial and r['segment']>1]
        b = [r for r in segments if r['group']==reference and r['segment']>1]
        for x,y in zip(a,b,strict=True):
            keys = ('segment','old_model','model','action')
            if any(x[k]!=y[k] for k in keys):
                raise ValueError('EXT paired rows must refer to the same segment, direction and lifecycle')
            paired.append(dict(trial=trial, reference=reference, **{k:x[k] for k in keys},
                               delta_total_s=x['total_s']-y['total_s'], delta_net_s=x['net_s']-y['net_s'],
                               delta_recovery_s=x['recovery_s']-y['recovery_s']))
    failures = failed_rounds(args.receipts)
    for group, run in runs.items():
        for item in run['tier']['adjustments']:
            if not any(f['run_id']==item['run_id'] and (f['memory_incident'] or {}).get('sha256')==item['receipt_sha256']
                       and item['incident'] in f['memory_events'][item['role']]
                       for f in failures[group]):
                raise ValueError(f'group {group}: downgrade lacks its pinned failed-round memory evidence')
    starts, supplements, start_failures = independent_starts(args.receipts, runs, segments, recovery)
    final = max([runs['05'], *supplements.values()],
                key=lambda run: max(node['after']['wall_ns'] for node in run['release_nodes'].values()))
    if not all(row['shmem_bytes']<GIB for row in final['release_nodes'].values()) or final['release_s']<60:
        raise ValueError('final group has no eligible dual-host cleanup')
    history = historical_ranges(args.history_segments) if args.history_segments else None
    markdown = report(runs,failures,segments,paired,history,starts)
    args.output.mkdir(parents=True,exist_ok=False)
    for name, rows in (('segments',segments),('pre-launch-standby',snapshots),('recovery-breakdown',recovery),('paired-comparisons',paired)):
        table(args.output/f'{name}.csv', rows)
    table(args.output/'independent-cold-starts.csv', starts)
    save(args.output/'final-cleanup.json', dict(run_id=Path(final['raw']['result']['path']).parent.name,
                                               common_zero_seconds=final['release_s'], nodes=final['release_nodes'],
                                               proof=final['raw']['release'], traces=final['raw']['release_traces'],
                                               tiers={g: dict(highest_passed=r['tier'], newest_failure=last_failure(failures[g]),
                                                              newest_memory_failure=last_memory_failure(failures[g]),
                                                              missing_measurements=r['missing_measurements'],
                                                              lmcache_mode=r['lmcache_mode']) for g,r in runs.items()}))
    (args.output/'REPORT.md').write_text(markdown,encoding='utf-8')
    derived = {p.name: dict(bytes=p.stat().st_size, sha256=digest(p)) for p in sorted(args.output.iterdir())}
    save(args.output/'evidence-index.json', dict(schema='v7-extreme', spec_sha256=SPEC_SHA256, sequence=SEQUENCE,
                                               runs=runs, failures=failures, n_per_group=1, history=history,
                                               independent_cold_starts=supplements,
                                               independent_cold_start_failures=start_failures,
                                               derived_artifacts=derived))


if __name__ == '__main__':
    main()
