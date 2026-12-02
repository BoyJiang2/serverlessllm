"""Admit and run a single EXT group on qjhs003, with the existing v7 Guards."""
from argparse import ArgumentParser
import fcntl
import json
from pathlib import Path
import re
import socket
import subprocess
import sys
from tempfile import TemporaryDirectory
import time

from preflight import digest, read, save
from tiers import SPEC_SHA256, TIERS

BASE = Path(__file__).resolve().parent
CPU = BASE/'receipts/preflight-r3'
BOOKING_TOOLS = Path('/data/brick2/boyjiang/pd-1p1d-baselines/tmp/v7-nvme-series-20261130')
RUN_BUDGET = {'B1': 5700, 'B2': 7500}
CLEANUP = {'B1': 660, 'B2': 540}


def run_budget(chosen):
    if chosen.get('cold_start_model'):
        # 单段上限覆盖独立建池和较慢的冷盘首载。
        return 2150 if chosen['group'] == '03' else 1800
    # 最大 KV 池的末次 Kimi 回访可能从接近全冷的权重页恢复。
    return 9000 if chosen['group'] == '05' else RUN_BUDGET[chosen['baseline']]


def cleanup_reserve(chosen):
    return 780 if chosen['group'] == '03' or chosen.get('store_cleanup_grace_s') else CLEANUP[chosen['baseline']]


def validated_preflight(runtime, chosen, cpu=CPU):
    from v7_disk_ledger import verify_nvme_hash_pair

    group = chosen['group']
    folders = {role: cpu/f'CPU-{group}-{role}' for role in ('P', 'D')}
    pin = digest(runtime/'extreme-config-lock.json')
    for folder in folders.values():
        row = read(folder/'dry-run.json')
        if row['passed'] is not True or row['launched_containers'] != 0 or row['lock_sha256'] != pin:
            raise ValueError(f'missing current CPU launch evidence: {folder}')
        if cold := chosen.get('cold_start_model'):
            main = read(BASE/'receipts'/f'accepted-{group}.json')
            if row['cold_start_model'] != cold or row['main_result_sha256'] != main['sha256']:
                raise ValueError('CPU check did not compare with the accepted main run')
    contract = read(cpu/f'CPU-{group}-contracts.json')
    if contract['passed'] is not True or (contract['pool_gib'], contract['store_gib']) != (chosen['host_kv']['P'], chosen['store']):
        raise ValueError('CPU result gate did not test the locked capacities')
    if contract.get('cold_start_model') != chosen.get('cold_start_model'):
        raise ValueError('CPU contract checks did not test the locked single model')
    verify_nvme_hash_pair({role: folder/'weights.json' for role, folder in folders.items()})
    subprocess.run(['sha256sum','-c','--quiet','SHA256SUMS'], cwd=runtime, check=True)
    return folders


def booking_for(chosen, snapshot, deadline):
    from v7_probe_queue import CLEANUP_RESERVE, booking_nodes

    required = deadline+cleanup_reserve(chosen)
    handoff = snapshot.get('next_holder_handoff')
    if not handoff:
        return booking_nodes(BASE, snapshot, required-CLEANUP_RESERVE)
    now = time.time_ns()//1_000_000
    continuation = handoff.get('accepted_run_id')
    current = handoff.get('current_holder') is True
    eligible = {'03'} if current else (set(TIERS) - {'01'} if continuation else {'01'})
    if (chosen['group'] not in eligible or (current and (continuation or handoff.get('prior_run_id')))
            or not handoff.get('user_attestation') or not handoff.get('next_holder')
            or not -5000 <= now-snapshot['observed_ms'] <= 120_000):
        raise ValueError('the user handoff is stale or does not cover this dispatch')
    previous = None
    if continuation:
        accepted = read(BASE/'receipts/accepted-01.json')
        if accepted['run_id'] != continuation or accepted['passed'] is not True:
            raise ValueError('handoff continuation requires the accepted B1-MIN run')
        case = BASE/'receipts/attempts'/continuation
        previous = read(case/'booking-api-readback.json')
        if (previous['run_id'] != continuation or read(case/'terminal.json') != accepted
                or digest(Path(accepted['path'])) != accepted['sha256']
                or previous['next_holder_handoff']['next_holder'] != handoff['next_holder']):
            raise ValueError('handoff continuation differs from the accepted borrowed slot')
    elif prior := handoff.get('prior_run_id'):
        if not re.fullmatch(re.escape(chosen['run_prefix'])+r'\d{8}T\d{6}Z', prior):
            raise ValueError('handoff retry must name a prior B1-MIN run')
        case = BASE/'receipts'/'attempts'/prior
        terminal = read(case/'terminal.json')
        previous = read(case/'booking-api-readback.json')
        original = {key: handoff[key] for key in ('next_holder', 'user_attestation')}
        if (terminal['run_id'] != prior or terminal['passed'] is not False or previous['run_id'] != prior
                or previous['next_holder_handoff'] != original):
            raise ValueError('handoff retry does not match the original failed attempt')
    template = read(BASE/'device-template.json')
    for role, host in (('P','qjhs003'),('D','qjhs002')):
        rows = [r for r in snapshot['bookings'] if r['resource_id']==f'h20/{host}' and r['kind'] in (None,'gpu')]
        active = [r for r in rows if r['start_ms'] <= now < r['end_ms']]
        if len(active)!=1:
            raise ValueError(f'{host} has no unique current reservation')
        start, = active
        windows = [start]
        if current:
            if start['user'] != handoff['next_holder']:
                raise ValueError(f'{host} does not have the confirmed current holder')
            # 借用段结束后只接本账号无缝衔接的预约。
            while windows[-1]['end_ms'] < required * 1000:
                following = [r for r in rows if r['user'] == 'boyjiang'
                             and r['start_ms'] == windows[-1]['end_ms'] and r['end_ms'] > r['start_ms']]
                if len(following) != 1:
                    break
                windows.extend(following)
        elif continuation:
            if start['user'] != handoff['next_holder'] or start not in previous['bookings']:
                raise ValueError(f'{host} is outside the current borrowed slot')
        elif start['user'] == 'boyjiang':
            following = [r for r in rows if r['start_ms']==start['end_ms'] and r['user']==handoff['next_holder']]
            if len(following) != 1:
                raise ValueError(f'{host} does not have the confirmed next holder')
            windows.extend(following)
        elif (previous is None or start['user'] != handoff['next_holder'] or start not in previous['bookings']
              or not any(r['resource_id'] == start['resource_id'] and r['user'] == 'boyjiang'
                         and r['end_ms'] == start['start_ms'] for r in previous['bookings'])):
            raise ValueError(f'{host} is outside the original handoff')
        if windows[-1]['end_ms'] < required*1000:
            raise ValueError(f'{host} does not have the confirmed next holder or enough time for release')
        template[role].update(booking_id=start['id'], booking_start_wall=start['start_ms']//1000,
                              booking_end_wall=required, booking_windows=windows)
    return template


def verify_b2_ledger(witness, receipts=BASE/'receipts'):
    run = witness['run_id']
    disk = receipts/'attempts'/run/'b2-disk-readback.json'

    def verify(path):
        row = read(path)
        if row['run_id'] != run or row['result_sha256'] != witness['sha256']:
            raise ValueError(f'B2 disk readback does not belong to {run}')

    if not disk.exists():
        with TemporaryDirectory(dir=disk.parent) as work:
            staged = Path(work)/disk.name
            command = BASE/'runtime/01/v7_disk_ledger.py'
            subprocess.run(['python3','-B',command,'--readback-b2',Path(witness['path']).parent,'--output',staged],
                           check=True, timeout=180)
            verify(staged)
            # 文件先在同盘写完并验证，保留已存在的正式账本。
            try:
                disk.hardlink_to(staged)
            except FileExistsError:
                pass
    verify(disk)


def dispatch(runtime, snapshot, notice, cpu):
    from v6_admission import build
    from v6_local_worker import plan, preflight
    from v6_plan import IP, LOCAL, RUN_ROOTS
    from v6_round import cmd, run
    from v7_disk_ledger import verify_nvme_manifest

    chosen = read(runtime/'extreme-config-lock.json')
    group, baseline = chosen['group'], chosen['baseline']
    cold = chosen.get('cold_start_model')
    receipts = BASE/'receipts'
    outputs = receipts/'cold-starts' if cold else receipts
    output = outputs/(f'accepted-{group}-{cold}.json' if cold else f'accepted-{group}.json')
    if cold != snapshot.get('cold_start_model') or (cold is not None and cold not in ('G','D')):
        raise ValueError('booking readback and the single cold-start model differ')
    if (socket.gethostname().split('.')[0] not in {'qjhs3', 'qjhs003'}
            or digest(BASE/'EXTREME-TIERS-SPEC.md') != SPEC_SHA256 or chosen['spec_sha256'] != SPEC_SHA256):
        raise ValueError('EXT launch requires the owning controller and exact specification')
    with (LOCAL['P']/'locks/v7-autopilot.lock').open('a') as guard:
        fcntl.flock(guard, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if output.exists():
            raise ValueError('the requested result has already been frozen')
        for prior in TIERS:
            accepted = receipts/f'accepted-{prior}.json'
            if cold or prior < group:
                receipt = read(accepted)
                path = Path(receipt['path'])
                main = read(path)
                if digest(path) != receipt['sha256'] or main['passed'] is not True:
                    raise ValueError(f'cannot continue without frozen accepted group {prior}')
                if cold and prior == group:
                    geometry = {key: chosen[key] for key in ('group','host_kv','store','adjustments')}
                    if (main['run_id'] != chosen['main_run_id']
                            or {key: main['extreme_tier'][key] for key in geometry} != geometry):
                        raise ValueError('cold-start pools and accepted main group differ')
                if TIERS[prior][0].startswith('B2'):
                    verify_b2_ledger(receipt)
            elif accepted.exists():
                raise ValueError(f'frozen group {prior} is already complete')
        folders = validated_preflight(runtime, chosen, cpu)
        for repair in chosen['adjustments']:
            proof = BASE/'receipts'/'attempts'/repair['run_id']/'memory-incident.json'
            observed = read(proof)
            node = observed['roles'][repair['role']]
            key = {'memavailable_below_50_gib': 'below_floor', 'oom': 'oom_state_files'}[repair['incident']]
            if (digest(proof) != repair['receipt_sha256'] or observed['run_id'] != repair['run_id']
                    or observed['group'] != group or not node[key]):
                raise ValueError('tier adjustment is not backed by its archived host memory incident')
        run_id = snapshot['run_id']
        if not run_id.startswith(chosen['run_prefix']):
            raise ValueError('booking API readback does not belong to this EXT tier')
        deadline = int(time.time()) + run_budget(chosen)
        booking = booking_for(chosen,snapshot,deadline)
        argv = ['python3','-B',runtime/'v6_local_worker.py']
        planned = {'P': plan(run_id,'EXT','P',None),
                   'D': json.loads(subprocess.check_output(cmd('D',argv+['plan',run_id,'EXT']), timeout=50))}
        preflight(planned['P'])
        subprocess.check_output(cmd('D',argv+['preflight',run_id,'EXT']), timeout=50)
        check = ('import json,sys; from pathlib import Path; sys.path.insert(0,sys.argv[1]); '
                 'from v7_disk_ledger import verify_nvme_manifest; '
                 'print(json.dumps(verify_nvme_manifest(json.load(sys.stdin),*map(Path,sys.argv[1:]))))')
        paths = {role: (folder/'mounts.json', folder/'weights.json') for role, folder in folders.items()}
        nvme = {'P': verify_nvme_manifest(planned['P'], runtime, *paths['P']),
                'D': json.loads(subprocess.check_output(cmd('D',['python3','-B','-c',check,runtime,*paths['D']]),
                                                        input=json.dumps(planned['D']), text=True, timeout=60))}
        for role in IP:
            raw = subprocess.check_output(cmd(role,['cat','/proc/meminfo']), text=True, timeout=8)
            stats = {line.split(':')[0]: int(line.split()[1]) for line in raw.splitlines()
                     if line.split(':')[0] in {'MemAvailable', 'Shmem'}}
            if stats['MemAvailable'] < (50 << 20) or stats['Shmem'] >= (1 << 20):
                raise ValueError(f'{role} failed idle RAM / Shmem admission')
        booking = booking_for(chosen,snapshot,deadline)
        options = {'v7_b1_config' if baseline == 'B1' else 'v7_b2_config': {'direct_s1': True}}
        if snapshot.get('next_holder_handoff'):
            options['handoff_message'] = snapshot['next_holder_handoff']['user_attestation']
        admission = build(run_id, booking, deadline, notice, **options)
        case = outputs/'attempts'/run_id
        case.mkdir(parents=True, exist_ok=False)
        handoff = case/'nvme-handoff.json'
        save(handoff, dict(schema='v7-nvme-handoff', run_id=run_id, baseline=baseline, sequence='EXT',
                           proofs=nvme, runtime_sha256=digest(runtime/'SHA256SUMS'), nodes=admission['nodes']))
        admission['v7_nvme'] = dict(path=str(handoff), sha256=digest(handoff),
                                    lock_sha256=digest(runtime/'nvme-config-lock.json'))
        save(case/'booking-api-readback.json',snapshot)
        save(case/'admission.json',admission)
        result = run(run_id,'EXT',None,admission)
        result_path = RUN_ROOTS['P']/run_id/'result.json'
        witness = dict(run_id=run_id, path=str(result_path), sha256=digest(result_path), passed=result['passed'])
        save(case/'terminal.json',witness)
        if result['passed']:
            save(output,witness)
            if baseline == 'B2':
                try:
                    verify_b2_ledger(witness, outputs)
                except (OSError, ValueError, subprocess.SubprocessError) as error:
                    print(f'{run_id} passed GPU acceptance; B2 disk readback pending: {error}', file=sys.stderr)
        return witness


def detach(runtime, snapshot, notice, cpu):
    chosen = read(runtime/'extreme-config-lock.json')
    run_id = snapshot['run_id']
    if not re.fullmatch(re.escape(chosen['run_prefix'])+r'\d{8}T\d{6}Z', run_id):
        raise ValueError('booking API readback does not name this EXT tier')
    booking_for(chosen,snapshot,int(time.time())+run_budget(chosen))
    controller = BASE/'receipts'/'controllers'/run_id
    controller.mkdir(parents=True, exist_ok=False)
    proof = controller/'booking-api-readback.json'
    save(proof,snapshot)
    log_path = controller/'controller.log'
    entry = Path(__file__).resolve()
    with log_path.open('xb') as log:
        child = subprocess.Popen([sys.executable,'-B',entry,runtime,proof,'--prior-notice',notice,
                                  '--cpu-receipts',cpu,'--write-exit',controller/'exit.json'],
                                 cwd=BASE,stdin=subprocess.DEVNULL,stdout=log,stderr=subprocess.STDOUT,
                                 start_new_session=True)
    info = dict(run_id=run_id, controller_pid=child.pid, log_path=str(log_path),
                exit_path=str(controller/'exit.json'), submitted_ns=time.time_ns())
    save(controller/'controller.json',info)
    return info


def main():
    parser = ArgumentParser(description=__doc__)
    parser.add_argument('runtime', type=Path)
    parser.add_argument('booking_readback', type=Path)
    parser.add_argument('--prior-notice', required=True)
    parser.add_argument('--cpu-receipts', type=Path, default=CPU)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument('--check-only', action='store_true')
    mode.add_argument('--detach', action='store_true')
    mode.add_argument('--write-exit', type=Path)
    args = parser.parse_args()
    runtime = args.runtime.resolve(strict=True)
    cpu_receipts = args.cpu_receipts.resolve(strict=True)
    sys.path[:0] = [str(runtime), str(BOOKING_TOOLS)]
    if args.check_only:
        validated_preflight(runtime, read(runtime/'extreme-config-lock.json'), cpu_receipts)
        print('EXT_CPU_CHAIN_OK')
        return
    snapshot = read(args.booking_readback)
    if args.detach:
        print(json.dumps(detach(runtime,snapshot,args.prior_notice,cpu_receipts)),flush=True)
        return
    try:
        result = dispatch(runtime,snapshot,args.prior_notice,cpu_receipts)
    except BaseException as error:
        if args.write_exit:
            save(args.write_exit,dict(run_id=snapshot['run_id'],returned=False,
                                      error=f'{type(error).__name__}: {error}'))
        raise
    if args.write_exit:
        save(args.write_exit,dict(run_id=snapshot['run_id'],returned=True,passed=result['passed']))
    print(json.dumps(result), flush=True)
    raise SystemExit(not result['passed'])


if __name__ == '__main__':
    main()
