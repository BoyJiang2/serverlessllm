"""Classify a failed EXT run before proposing a lower capacity."""
from argparse import ArgumentParser
from hashlib import sha256
import json
from pathlib import Path
import subprocess
import sys

from preflight import digest, read
from tiers import tier

FLOOR = 50 << 30


def local_exit_witness(root):
    files = list(root.glob('[KGD]/output/*/exit.json'))
    files.extend((root/'sidecars').glob('*-exit.json'))
    return [dict(path=str(path), sha256=digest(path)) for path in sorted(files) if read(path).get('OOMKilled') is True]


def below_floor(sample):
    if not isinstance(sample, dict):
        return None
    host = sample.get('host_bytes')
    available = host.get('MemAvailable') if isinstance(host, dict) else None
    return sample if type(available) is int and 0 <= available < FLOOR else None


def local_memory_witness(root, role):
    plan = read(root/'local-plan.json')
    if (plan['run_id'], plan['role']) != (root.name, role):
        raise ValueError(f'{role} memory evidence does not match the local run plan')
    witness = dict(oom_state_files=local_exit_witness(root))
    for suffix in ('below-floor', 'over-limit'):
        path = root/f'memory-{role}-{suffix}.json'
        if not path.is_file():
            continue
        raw = path.read_bytes()
        marker = json.loads(raw)
        sample = below_floor(marker.get('sample'))
        if sample is None:
            continue
        if suffix == 'below-floor':
            if (marker.get('run_id'), marker.get('role')) != (root.name, role):
                raise ValueError(f'{role} floor marker does not match the local run plan')
        else:
            host = sample['host_bytes']
            total = host.get('MemTotal')
            if type(total) is not int or marker.get('host_used_bytes') != total-host['MemAvailable']:
                raise ValueError(f'{role} legacy marker does not match the host sample')
        witness.update(below_floor=sample, floor_marker=dict(path=str(path), sha256=sha256(raw).hexdigest()))
        break
    return witness


def preserve_receipt(path, value):
    encoded = (json.dumps(value, indent=2, sort_keys=True) + '\n').encode()
    try:
        with path.open('xb') as target:
            target.write(encoded)
    except FileExistsError:
        recorded = path.read_bytes()
        if json.loads(recorded) != value:
            raise ValueError(f'existing receipt differs from the verified evidence: {path}')
        return recorded
    return encoded


def decide(runtime, result_path, evidence_out):
    from v6_plan import RUN_ROOTS
    from v6_round import cmd

    result = read(result_path)
    chosen = result['extreme_tier']
    run = result['run_id']
    if (result['passed'] is not False or result_path != RUN_ROOTS['P']/run/'result.json'
            or digest(runtime/'extreme-config-lock.json') != result['extreme_lock_sha256']):
        raise ValueError('provide the owning EXT runtime and failed result.json')
    release = result.get('release') or {}
    if release.get('handoff_eligible') is not True or release.get('common_zero_seconds', 0) < 60:
        raise ValueError('complete and verify cleanup before deciding a rerun')
    group = chosen['group']
    roles = {}
    for role, root in RUN_ROOTS.items():
        args = ['python3','-B',Path(__file__).resolve(),'--local-memory',root/run,role]
        witness = json.loads(subprocess.check_output(cmd(role,args), timeout=24))
        row = (result.get('memory') or {}).get('prefill' if role=='P' else 'decode') or {}
        # 审计因真实触线退出非零时，有效样本仍保存在节点回执内。
        row = row.get('node_receipt', row)
        if not isinstance(row, dict) or (row.get('run_id'), row.get('role')) != (run, role):
            row = {}
        sample = below_floor(row.get('min_available_sample')) or witness.get('below_floor')
        roles[role] = dict(witness, memory_window_complete=row.get('window_complete'), below_floor=sample)
    evidence = dict(run_id=run, group=group, result_path=str(result_path), result_sha256=digest(result_path), roles=roles)
    pin = sha256(preserve_receipt(evidence_out, evidence)).hexdigest()
    adjustments = chosen['adjustments'].copy()
    for role, row in roles.items():
        if not (row['below_floor'] or row['oom_state_files']):
            continue
        if group in {'01','04'} or group in {'02','05'} and role != 'P':
            raise ValueError(f'{chosen["name"]} has no permitted reduction for the observed {role} incident')
        adjustments.append(dict(run_id=run, role=role, decrease_gib=16 if group == '02' else 32,
                                incident='memavailable_below_50_gib' if row['below_floor'] else 'oom', receipt_sha256=pin))
    if adjustments == chosen['adjustments']:
        raise ValueError('no observed host memory incident; investigate the actual failure with capacity unchanged')
    return tier(group, adjustments)


def main():
    parser = ArgumentParser(description=__doc__)
    local = parser.add_mutually_exclusive_group()
    local.add_argument('--local-oom', type=Path)
    local.add_argument('--local-memory', nargs=2, metavar=('RUN_ROOT', 'ROLE'))
    parser.add_argument('--runtime', type=Path)
    parser.add_argument('--failure', type=Path)
    parser.add_argument('--memory-evidence', type=Path)
    parser.add_argument('--adjustments-out', type=Path)
    args = parser.parse_args()
    if args.local_oom:
        print(json.dumps(local_exit_witness(args.local_oom)))
        return
    if args.local_memory:
        root, role = args.local_memory
        if role not in ('P', 'D'):
            parser.error('node-local evidence requires role P or D')
        print(json.dumps(local_memory_witness(Path(root), role)))
        return
    if not all([args.runtime,args.failure,args.memory_evidence,args.adjustments_out]):
        parser.error('provide runtime, failure and both output paths')
    sys.path.insert(0, str(args.runtime.resolve(strict=True)))
    proposed = decide(args.runtime, args.failure.resolve(strict=True), args.memory_evidence)
    preserve_receipt(args.adjustments_out, proposed['adjustments'])
    print(json.dumps(proposed))


if __name__ == '__main__':
    main()
