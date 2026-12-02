"""双机 SafeTensors 冷热页准入。只读元数据时用 inventory。"""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import socket
import subprocess
import sys
import tempfile
import time


ROOT = Path(__file__).resolve().parent
HELPER_REPO = Path('@@PROJECTS_ROOT@@/sllm-v4-pro/code')
HELPER_SHA = 'c66be2eae80e71a10189570e64da269e87426be9057e1d4b4320812525710d83'
NODES = {'@@P_HOST@@': 'P', '@@P_HOST@@': 'P', '@@D_HOST@@': 'D', '@@D_HOST@@': 'D'}
RUN_DIRS = {
    'P': Path('@@VOLUME_2@@@@ACCOUNT_SUFFIX@@/pd-1p1d-baselines/runs'),
    'D': Path('@@VOLUME_1@@@@ACCOUNT_SUFFIX@@/pd-1p1d-baselines/runs'),
}
INDEX_SHA = {
    'kimi': '00a982d005d6e39b25cfcb379a7e6d57f393fc0346e70892ea4271c259c0d1e3',
    'glm53': 'e0fe7f28c1f853d4824e4d796374e3dacf1fe470988773952c79b063768134bf',
    'v4': 'a3a39b9ccb4e729851922fc9c770f5c5755e7b9d7e96cd02c23f0e12b5e25cb9',
}


def require(condition, message):
    if not condition:
        raise ValueError(message)


def sha(data):
    return hashlib.sha256(data).hexdigest()


def cache_helper():
    require(sha((HELPER_REPO / 'benchmarks/v4_cache_state.py').read_bytes()) == HELPER_SHA,
            'cache helper differs from reviewed source')
    sys.path[:0] = [str(HELPER_REPO / 'benchmarks'), str(HELPER_REPO / 'sllm_store')]
    import v4_cache_state
    return v4_cache_state


def frozen_models():
    return json.loads((ROOT / 'receipts/stage0-engine-artifact-audit-20261122.json').read_text())['models']


def check_shards(rows, expected):
    require(len(rows) == expected['shards']
            and all(type(size) is int and size > 0 for _, size in rows)
            and sum(size for _, size in rows) == expected['shard_bytes']
            and sha(json.dumps(sorted(rows), separators=(',', ':')).encode())
            == expected['shard_names_and_sizes_sha256'],
            'SafeTensors shard names or sizes differ from the frozen checkpoint')


def checkpoint_inventory(model_dir, index_sha, expected, source_stat):
    data = (model_dir / 'model.safetensors.index.json').read_bytes()
    require(sha(data) == index_sha, 'SafeTensors checkpoint index SHA-256 changed')
    require(sha((model_dir / 'config.json').read_bytes()) == expected['config_sha256'],
            'model configuration SHA-256 changed')
    names = sorted(set(json.loads(data)['weight_map'].values()))
    require(len(names) == expected['shards'] and
            all(Path(name).name == name and name.endswith('.safetensors') for name in names) and
            set(names) == {path.name for path in model_dir.glob('*.safetensors')},
            'SafeTensors shard set differs from the frozen checkpoint')
    files = {str(model_dir / name): source_stat(model_dir / name) for name in names}
    check_shards([(Path(path).name, info['bytes']) for path, info in files.items()], expected)
    return files


def checkpoint_policy(model, role, expected, protocol):
    if protocol == 'v6':
        matrix = json.loads((ROOT / 'configs/formal-matrix.json').read_bytes())
        require(matrix['protocol'] == 'v6', 'v6 cache admission requires the active v6 matrix')
        code = {'kimi': 'K', 'glm53': 'G', 'v4': 'D'}[model]
        root = matrix['runtime'][code]['checkpoints'][role]
        # 全本地 NVMe 矩阵三模型均走 XFS，混合介质矩阵沿用原规则。
        fs = 'xfs' if ('v7_nvme' in matrix or model == 'kimi'
                       or (model, role) == ('v4', 'D')) else 'nfs4'
        return Path(root), fs
    return (Path(expected.get('p_d') or expected[role.lower()]),
            expected.get('filesystem', expected.get('both_local_filesystems')))


def model_plan(model, role, helper, protocol='v4'):
    expected = frozen_models()[model]
    checkpoint, fs = checkpoint_policy(model, role, expected, protocol)
    mount = subprocess.check_output(
        ['findmnt', '--noheadings', '--target', checkpoint, '--output', 'FSTYPE,SOURCE'],
        text=True).split()
    require(len(mount) == 2 and mount[0] == fs, 'checkpoint filesystem changed')
    if fs == 'nfs4':
        source = '@@ARCHIVE_ADDRESS@@:/mnt/raid'
        subtree = '/' + checkpoint.relative_to('/mnt/raid').as_posix()
        require(mount[1] in (source, f'{source}[{subtree}]', f'{source}{subtree}'), 'checkpoint NFS source changed')
        mount[1] = source
    files = checkpoint_inventory(checkpoint, INDEX_SHA[model], expected, helper.source_stat)
    return files, {
        'protocol': protocol, 'model': model, 'role': role, 'hostname': socket.gethostname().split('.')[0],
        'boot_id': Path('/proc/sys/kernel/random/boot_id').read_text().strip(),
        'checkpoint': str(checkpoint), 'index_sha256': INDEX_SHA[model], 'shards': len(files),
        'shard_bytes': expected['shard_bytes'], 'mount_fs': fs, 'mount_source': mount[1],
        'scope': 'NFS client page cache' if fs == 'nfs4' else 'local XFS page cache',
    }


def page_counts(rows, condition):
    require(rows and all(type(row['pages']) is int and type(row['resident_pages']) is int
                        and 0 <= row['resident_pages'] <= row['pages']
                        and row['pages'] > 0 for row in rows), 'invalid mincore page counts')
    total = sum(row['pages'] for row in rows)
    resident = sum(row['resident_pages'] for row in rows)
    # 用整数比较，严格保留冷页 <1% 和热页 >=99.5% 的边界。
    passed = (100 * resident < total if condition == 'cold'
              else 200 * resident >= 199 * total)
    require(condition in ('cold', 'hot') and passed, f'{condition} cache admission failed')
    return dict(total_pages=total, resident_pages=resident, resident_ratio=resident / total)


def admit(files, identity, output, deadline, run_id, helper, condition='cold'):
    for path in files:
        helper.mincore_visibility(Path(path))
    preparation = [helper.prepare_file(Path(path), spec, condition, deadline)
                   for path, spec in sorted(files.items())]
    result = helper.run_cache(files, 'safetensors_inputs', 'check', output, deadline, run_id)
    with (output / 'requested-preparation.json').open('x') as stream:
        json.dump(dict(mode=condition, files=preparation), stream)
    counts = page_counts(result['files'], condition)
    return dict(identity, run_id=run_id, condition=condition,
                page_cache_receipt_sha256=sha((output / 'summary.json').read_bytes()),
                preparation_receipt_sha256=sha((output / 'requested-preparation.json').read_bytes()),
                verified_monotonic_ns=result['verification_complete_ns'], **counts)


def pair_admissions(prefill, decode):
    models = frozen_models()
    pair = []
    for role, directory in [('P', prefill), ('D', decode)]:
        marker = json.loads((directory / 'admission.json').read_bytes())
        raw = (directory / 'summary.json').read_bytes()
        result = json.loads(raw)
        require(marker['role'] == role and NODES.get(marker['hostname']) == role
                and marker['page_cache_receipt_sha256'] == sha(raw),
                'cold receipt role or bound summary differs')
        prep_raw = (directory / 'requested-preparation.json').read_bytes()
        prep = json.loads(prep_raw)
        condition = marker['condition']
        require(result['mode'] == 'check' and result['kind'] == 'safetensors_inputs'
                and marker['preparation_receipt_sha256'] == sha(prep_raw)
                and prep['mode'] == condition
                and result['identity']['run_id'] == marker['run_id']
                and result['identity']['clock_id'] == 'CLOCK_MONOTONIC'
                and result['identity']['boot_id'] == marker['boot_id']
                and result['identity']['container_hostname'].split('.')[0] == marker['hostname']
                and result['verification_complete_ns'] == marker['verified_monotonic_ns'],
                'page residency receipt lacks the matching execution evidence')
        model = marker['model']
        expected = models[model]
        protocol = marker.get('protocol', 'v4')
        require(protocol in ('v4', 'v6'), 'unsupported cache admission protocol')
        checkpoint, fs = checkpoint_policy(model, role, expected, protocol)
        scope = 'NFS client page cache' if fs == 'nfs4' else 'local XFS page cache'
        files = result['files']
        counts = page_counts(files, condition)
        require(all(marker[key] == value for key, value in counts.items()), 'page counters do not match raw evidence')
        check_shards([(row['file'], row['bytes']) for row in files], expected)
        require(marker['index_sha256'] == INDEX_SHA[model]
                and marker['shards'] == expected['shards']
                and marker['shard_bytes'] == expected['shard_bytes']
                and marker['checkpoint'] == str(checkpoint) and marker['mount_fs'] == fs
                and marker['scope'] == scope
                and (fs != 'nfs4' or marker['mount_source'] == '@@ARCHIVE_ADDRESS@@:/mnt/raid')
                and all(str(Path(marker['checkpoint']) / row['file']) == row['source_path'] for row in files)
                and {row['source_path'] for row in files} == {row['source_path'] for row in prep['files']}
                and all(row['mode'] == condition and row['complete_ns'] < result['verification_begin_ns']
                        for row in prep['files']),
                'residency summary does not cover the prepared checkpoint')
        pair.append(marker)
    p, d = pair
    require(p['boot_id'] != d['boot_id'] and p.get('protocol', 'v4') == d.get('protocol', 'v4')
            and all(p[key] == d[key] for key in ('run_id', 'segment', 'model', 'index_sha256',
                                               'shards', 'shard_bytes', 'condition')),
            'P and D residency receipts do not represent the same segment and checkpoint')
    scope = p['scope'] if p['scope'] == d['scope'] else 'per-node checkpoint page cache'
    return {'status': 'pass', 'scope': scope, 'condition': p['condition'], 'P': p, 'D': d}


def admit_nfs_in_runc(args, role, base, output, checkpoint):
    from v6_local_worker import docker_env
    from v6_plan import MATRIX, read

    env, _ = docker_env(role)
    spec = read(MATRIX)['runtime']['K']
    require(not output.exists(), 'cold page evidence already exists')
    # 只给独立 CPU 容器 FOWNER；权重和脚本只读，不挂载本轮密钥。
    staging = Path(tempfile.mkdtemp(prefix='nfs-admission-', dir=base))
    staging.chmod(0o733)
    name = f'pd-cold-{role}-{staging.name}'
    mounts = [(ROOT, ROOT, ',readonly'), (HELPER_REPO, HELPER_REPO, ',readonly'),
              (checkpoint, checkpoint, ',readonly'), (staging, base, '')]
    launch = ['docker', 'run', '--rm', '--name', name, '--runtime', 'runc',
              '--user', '0:0', '--cap-drop', 'ALL', '--cap-add', 'FOWNER',
              '--security-opt', 'no-new-privileges', '--network', 'none', '--read-only',
              '--hostname', socket.gethostname().split('.')[0], '--env', 'NVIDIA_VISIBLE_DEVICES=void',
              '--env', 'CUDA_VISIBLE_DEVICES=', '--log-opt', 'max-size=100m', '--log-opt', 'max-file=3']
    for src,dst,option in mounts:
        launch.extend(['--mount', f'type=bind,source={src},target={dst}{option}'])
    # 回执位于私有 run 目录。容器退出前允许宿主进程移动目录、读回原始回执。
    scanner = """
import os
from pathlib import Path
import runpy
import sys

output = Path(sys.argv.pop(1))
os.umask(0)
sys.argv.pop(0)
try:
    runpy.run_path(sys.argv[0], run_name="__main__")
finally:
    if output.is_dir():
        for evidence in output.iterdir():
            evidence.chmod(0o644)
"""
    seconds = (args.deadline_monotonic_ns - time.monotonic_ns())/1e9
    require(seconds > 5, 'insufficient time for CPU cold page admission')
    try:
        raw = subprocess.check_output([*launch, '--entrypoint', '/usr/bin/timeout', spec['image_id'],
            '--kill-after=2s', f'{seconds-4:.3f}s', spec['python'], '-B', '-c', scanner, str(output), str(Path(__file__).resolve()),
            args.mode, args.model, '--protocol', args.protocol, '--run-id', args.run_id,
            '--step', str(args.step), '--deadline-monotonic-ns', str(args.deadline_monotonic_ns)],
            env=env, text=True, timeout=seconds)
    except subprocess.TimeoutExpired:
        subprocess.run(['docker', 'rm', '-f', name], env=env, timeout=3, capture_output=True)
        raise
    if json.loads(raw) != json.loads((staging/output.name/'admission.json').read_text()):
        raise ValueError('CPU cold page marker differs from its original receipt')
    (staging/output.name).rename(output)
    staging.rmdir()
    return raw


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    modes = parser.add_subparsers(dest='mode', required=True)
    inventory = modes.add_parser('inventory')
    inventory.add_argument('model', choices=tuple(INDEX_SHA))
    inventory.add_argument('--protocol', choices=('v4', 'v6'), default='v4')
    for condition in ('cold', 'hot'):
        scan = modes.add_parser(condition)
        scan.add_argument('model', choices=tuple(INDEX_SHA))
        scan.add_argument('--protocol', choices=('v4', 'v6'), default='v4')
        scan.add_argument('--run-id', required=True)
        scan.add_argument('--step', type=int, choices=range(1, 8), required=True)
        scan.add_argument('--deadline-monotonic-ns', type=int, required=True)
    paired = modes.add_parser('pair')
    paired.add_argument('prefill', type=Path)
    paired.add_argument('decode', type=Path)
    args = parser.parse_args()
    if args.mode == 'pair':
        print(json.dumps(pair_admissions(args.prefill, args.decode), sort_keys=True))
        return
    helper = cache_helper()
    role = NODES[socket.gethostname().split('.')[0]]
    if args.mode in ('cold', 'hot'):
        require(re.fullmatch(r'PD-[A-Za-z0-9-]+-\d{8}T\d{6}Z', args.run_id)
                and args.deadline_monotonic_ns > time.monotonic_ns(),
                'cache admission requires a safe run ID, segment, and future node-local deadline')
    files, identity = model_plan(args.model, role, helper, args.protocol)
    if args.mode == 'inventory':
        print(json.dumps(identity, sort_keys=True))
        return
    base = RUN_DIRS[role] / args.run_id
    require(base.is_dir() and base.resolve() == base, 'local controller-owned run path required')
    output = base / f'{args.mode}-{args.step:02d}-{args.model}-{role}'
    if args.protocol == 'v6' and identity['mount_fs'] == 'nfs4':
        caller = helper.mincore_identity()
        if not int(caller['cap_effective'], 16) & (1 << 3) and any(
                Path(path).stat().st_uid != os.geteuid() for path in files):
            print(admit_nfs_in_runc(args, role, base, output, Path(identity['checkpoint'])), end='')
            return
    accepted = admit(files, identity, output, args.deadline_monotonic_ns, args.run_id, helper, args.mode)
    marker = dict(accepted, segment=args.step)
    with (output / 'admission.json').open('x') as stream:
        json.dump(marker, stream, sort_keys=True)
    print(json.dumps(marker, sort_keys=True))


if __name__ == '__main__':
    main()
