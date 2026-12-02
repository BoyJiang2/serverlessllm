"""Recompute EXT comparisons from frozen results and raw stage endpoints."""
from argparse import ArgumentParser
import csv
from math import isfinite
import os
from pathlib import Path
from shlex import quote
from statistics import median
import subprocess

from preflight import digest, read, save
from tiers import SEQUENCE, SPEC_SHA256, TIERS, tier

ROLES = {'P': 'P', 'D': 'D'}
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
    cmd = ['ssh', '-o', 'BatchMode=yes', os.environ['SLLM_EXT_D_SSH']]
    size = int(subprocess.check_output(cmd + [f'stat -c %s -- {source}'], timeout=20))
    sha = subprocess.check_output(cmd + [f'sha256sum -- {source}'], timeout=30).split()[0].decode()
    return dict(host='D', path=str(path), bytes=size, sha256=sha)


def unpack_one(accepted_path, case_base, group):
    accepted = read(accepted_path)
    result_path = Path(accepted['path'])
    if digest(result_path) != accepted['sha256']:
        raise ValueError(f'result changed after acceptance: {result_path}')
    result = read(result_path)
    config = result['extreme_tier']
    run = result['run_id']
    root = result_path.parent
    expected_tier = tier(group, config['adjustments'])
    if (run != root.name or run != accepted['run_id'] or accepted['passed'] is not True or result['passed'] is not True
            or not run.startswith(expected_tier['run_prefix']) or result['baseline'] != expected_tier['baseline']
            or result['sequence'] != 'EXT'
            or ''.join(s['model'] for s in result['segments']) != SEQUENCE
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
           'plans': {}, 'release_traces': {}, 'memory_audits': {}, 'segments': []}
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
                or old != (SEQUENCE[index-1] if index else None)):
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
            files.append('cold-admission.json')
        if index:
            files.append('cross-model-namespace.json')
        if index >= 3:
            files.append('v7-prefix-return.json')
        raw['segments'].append(dict(segment=index+1, **{key:ref(step/key) for key in files}))
    return dict(tier=config, release_s=result['release']['common_zero_seconds'],
                release_nodes=result['release']['nodes'], acceptance=result['extreme_acceptance'],
                minimum_gib={r:memory[node]['min_available_bytes']/GIB for r, node in MEMORY_ROLES.items()},
                lmcache_mode=result['memory']['host_kv_pin_mode'],
                lmcache_resident_bytes=result['memory']['host_kv_resident_bytes'],
                lmcache_pinned_bytes=result['memory']['host_kv_registered_pinned_bytes'], raw=raw), lines, standby, recovery


def operator_stop(attempt, result_path, result):
    marker_path = attempt/'operator-stop.json'
    if not marker_path.is_file():
        return None
    marker = read(marker_path)
    original = result_path.parent/'release-both.json'
    supplemental = attempt/'operator-stop-release/release-both.json'
    refs = {key: ref(path) for key, path in [('result', result_path), ('original_release', original),
                                             ('supplemental_release', supplemental)]}
    released = read(supplemental)
    if (marker['run_id'] != result['run_id'] or marker['reason'] != 'user_requested_stop_until_tomorrow'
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
        failures[group].append(dict(run_id=run, tier=lock, errors=row['errors'],
                                    cause='、'.join(notes) or '运行或验收失败', memory_events=events,
                                    memory_windows_not_verified=missing, observation_errors=[ref(file) for file in observer],
                                    operator_stop=stopped,
                                    evidence=ref(result_path), memory_incident=ref(incident) if incident.is_file() else None))
    return failures


def triple(tier):
    return f"{tier['store']['P']:,} / {tier['store']['D']:,} / {tier['host_kv']['P']:,}"


def last_memory_failure(failures):
    return next((row for row in reversed(failures)
                 if not row.get('operator_stop') and any(row['memory_events'].values())), None)


def last_failure(failures):
    return next((row for row in reversed(failures) if not row.get('operator_stop')), None)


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


def report(runs, failures, segments, paired, history=None):
    model = {'K':'Kimi', 'D':'V4', 'G':'GLM'}
    result = ['# 1P+1D 宿主机内存池极端档位', '',
              'P 端运行 Prefill 和 Router，D 端运行 Decode，两机各 8 张 H20。',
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
    result.extend(['', '每组 7/7 金标、6/6 跨模型旧 KV 零命中及 4/4 同模型回访实读 512 token。'
                   '回访在同一请求上核对 P→D 实传，D 本地命中和重算均为 0。', '', '## 813 GiB 历史参考', '',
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
    result.extend(markdown_table(('段', '模型', 'P 驻留 %（小池 / 大池）', 'D 驻留 %（小池 / 大池）', '纯恢复（小池 / 大池，秒）'),
        ((a['segment'],model[a['model']],
          *(f"{a[f'{p}_before_target_resident_ratio']:.2%} / {b[f'{p}_before_target_resident_ratio']:.2%}" for p in ROLES),
          f"{a['recovery_s']:.3f} / {b['recovery_s']:.3f}") for a,b in zip(small,large,strict=True))))
    differences = [b['P_before_target_resident_ratio']-a['P_before_target_resident_ratio'] for a,b in zip(small,large,strict=True)]
    elapsed = [b['recovery_s']-a['recovery_s'] for a,b in zip(small,large,strict=True)]
    result.extend(['', f"扩容后，P 端 4 个回访位置有 {sum(d<0 for d in differences)} 个驻留比例下降，"
                   f"驻留率差值中位数为 {100*median(differences):+.2f} 个百分点，纯恢复差值中位数为 {median(elapsed):+.3f} 秒。"
                   '这些差异描述本次运行。', '',
                   '[逐段 CSV](segments.csv) · [待机驻留](pre-launch-standby.csv) · [恢复拆解](recovery-breakdown.csv) · '
                   '[同段配对](paired-comparisons.csv) · [原始证据与磁盘、JIT 账本索引](evidence-index.json)', ''])
    return '\n'.join(result)


def recompute_published(bundle, output):
    """Recompute the accepted projection without the larger raw log archive."""
    rows, states = [], {}
    for entry in read(bundle / 'status.json')['groups']:
        group = entry['group']
        states[group] = entry['status']
        if entry['status'] != 'accepted':
            continue
        path = bundle / entry['file']
        if digest(path) != entry['sha256']:
            raise ValueError(f'published tier receipt changed: {group}')
        result = read(path)
        release = result['release']
        segments = result['segments']
        if (result['run_id'] != entry['run_id'] or not result['passed']
                or not release['passed'] or release['common_zero_seconds'] < 60
                or [row['step'] for row in segments] != list(range(7))
                or ''.join(row['model'] for row in segments) != SEQUENCE):
            raise ValueError(f'published tier does not qualify: {group}')
        for row in segments:
            timing = row['timing']
            rows.append(dict(group=group, run_id=result['run_id'], segment=row['step']+1,
                             old_model=row['old_model'], model=row['model'], action=row['action'],
                             total_s=timing['total_s'], net_s=timing['net_s']))
    stats = {}
    for group, state in states.items():
        switches = [row for row in rows if row['group']==group and row['segment']>1]
        stats[group] = dict(status=state, n_switches=len(switches),
                            median_total_s=median(r['total_s'] for r in switches) if switches else None,
                            median_net_s=median(r['net_s'] for r in switches) if switches else None)
    output.mkdir(parents=True, exist_ok=False)
    table(output/'segments.csv', rows)
    save(output/'summary.json', stats)


def main():
    parser = ArgumentParser(description=__doc__)
    parser.add_argument('receipts', type=Path)
    parser.add_argument('output', type=Path)
    parser.add_argument('--history-segments', type=Path, help='published 813 GiB rows beside their evidence-index.json')
    parser.add_argument('--published', action='store_true', help='read only the checked-in Tier 01/02 projections')
    args = parser.parse_args()
    if args.published:
        if args.history_segments:
            parser.error('--history-segments requires the full raw evidence mode')
        recompute_published(args.receipts, args.output)
        return
    runs, segments, snapshots, recovery = {}, [], [], []
    for group in TIERS:
        run, rows, standby, stages = unpack_one(args.receipts/f'accepted-{group}.json', args.receipts, group)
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
    final = runs['05']
    if not all(row['shmem_bytes']<GIB for row in final['release_nodes'].values()) or final['release_s']<60:
        raise ValueError('final group has no eligible dual-host cleanup')
    history = historical_ranges(args.history_segments) if args.history_segments else None
    markdown = report(runs,failures,segments,paired,history)
    args.output.mkdir(parents=True,exist_ok=False)
    for name, rows in (('segments',segments),('pre-launch-standby',snapshots),('recovery-breakdown',recovery),('paired-comparisons',paired)):
        table(args.output/f'{name}.csv', rows)
    save(args.output/'final-cleanup.json', dict(run_id=Path(final['raw']['result']['path']).parent.name,
                                               common_zero_seconds=final['release_s'], nodes=final['release_nodes'],
                                               proof=final['raw']['release'], traces=final['raw']['release_traces'],
                                               tiers={g: dict(highest_passed=r['tier'], newest_failure=last_failure(failures[g]),
                                                              newest_memory_failure=last_memory_failure(failures[g]),
                                                              lmcache_mode=r['lmcache_mode']) for g,r in runs.items()}))
    (args.output/'REPORT.md').write_text(markdown,encoding='utf-8')
    derived = {p.name: dict(bytes=p.stat().st_size, sha256=digest(p)) for p in sorted(args.output.iterdir())}
    save(args.output/'evidence-index.json', dict(schema='v7-extreme', spec_sha256=SPEC_SHA256, sequence=SEQUENCE,
                                               runs=runs, failures=failures, n_per_group=1, history=history,
                                               derived_artifacts=derived))


if __name__ == '__main__':
    main()
