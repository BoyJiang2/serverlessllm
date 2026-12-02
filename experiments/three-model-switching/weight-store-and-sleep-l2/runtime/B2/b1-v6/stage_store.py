"""Read-only inventory and post-copy verification for the frozen v6 B1 Store inputs."""
from argparse import ArgumentParser
from hashlib import sha256
import json
import os
from pathlib import Path
import shlex
import socket
import stat
import subprocess

from store_plan import ARTIFACTS, COMPLETE

D_HOST = '@@D_ADDRESS@@'
D_SSH = ['ssh', '-T', '-o', 'BatchMode=yes', '-o', 'StrictHostKeyChecking=yes',
         '-o', 'ConnectTimeout=8', D_HOST]
ROLES = {'@@P_HOST@@':'P', '@@P_HOST@@':'P', '@@D_HOST@@':'D', '@@D_HOST@@':'D'}
V4_LOCAL = Path('@@VOLUME_1@@@@ACCOUNT_SUFFIX@@/sllm-v4-pro-store/store-conversion-20261107T020633Z')
# 复用现有 B1 Store 交接中的负载和元数据指纹。
PINNED = {
    'G': (80, 757596880896,
          'c417daa56492cc1a0f99545e79a200b40621c156804c00a5ecd141e747e6f19d',
          '005cec8004f01cf1ddd7578b31a6e5097f8968db7d2893ebfa27c963a33523f0'),
    'D': (496, 877729513472,
          '42134068a1adbdece2f62e3559d71b1ebc19783f02cb24997f1a9ce9ec8ab400',
          '8769e3665d9ed2f50de9f78536baa5d72b196e11e37ffbf931f21d966d26051d'),
}
METADATA = set(('tensor_index.json raw_state.json COMPLETE.json grouped_state.json export_done.json '
                'config.json model.safetensors.index.json tokenizer_config.json tiktoken.model').split())
V4_RECEIPTS = {'CONVERSION_STARTED.json','ENGINE_SHUTDOWN.json','EXPORT_RECEIPTS.json'}


def file_sha(path):
    checksum = sha256()
    with path.open('rb') as stream:
        while chunk := stream.read(4 << 20):
            checksum.update(chunk)
    return checksum.hexdigest()


def inventory_sha(rows):
    return sha256(json.dumps(sorted(rows), separators=(',', ':')).encode()).hexdigest()


def payload_manifest(root, model, complete):
    if model == 'G':
        ranks = [(root/f'rank_{row["rank"]}',row['files']) for row in complete['ranks']]
    else:
        ranks = []
        for rank in range(8):
            grouped = json.loads((root/f'rank_{rank}/grouped_state.json').read_text())
            for group in grouped['groups']:
                path = root/'groups'/group['id']/f'rank_{rank}'
                ranks.append((path,json.loads((path/'raw_state.json').read_text())['files']))
    return {path/name:row['sha256'] for path,files in ranks
            for name,row in files.items() if name.startswith('tensor.data_')}


def inventory(root, model, verify_payload=False):
    if not root.is_dir() or root.resolve()!=root:
        raise ValueError(f'absent or linked artifact directory: {root}')
    data, metadata = [], []
    total_bytes = 0
    for path in root.rglob('*'):
        mode = path.lstat().st_mode
        if stat.S_ISDIR(mode):
            continue
        if not stat.S_ISREG(mode):
            raise ValueError(f'unexpected non-regular artifact entry: {path}')
        size = path.stat()
        name = path.relative_to(root).as_posix()
        total_bytes += size.st_size
        if path.name.startswith('tensor.data_'):
            data.append((name,size.st_size,size.st_mtime_ns))
        elif path.name in METADATA:
            metadata.append((name,file_sha(path)))
        elif model!='D' or name not in V4_RECEIPTS:
            raise ValueError(f'unexpected artifact file: {path}')
    complete_hash = dict(metadata).get('COMPLETE.json')
    observed = (len(data),sum(row[1] for row in data),inventory_sha(data),inventory_sha(metadata))
    if complete_hash!=COMPLETE[model] or observed!=PINNED[model]:
        raise ValueError(f'frozen {model} Store metadata, file sizes or mtimes differ: {root}')
    if verify_payload:
        complete = json.loads((root/'COMPLETE.json').read_text())
        expected = payload_manifest(root,model,complete)
        if set(expected)!={root/row[0] for row in data}:
            raise ValueError('payload checksum manifest does not cover all fragments')
        for path,checksum in sorted(expected.items()):
            if file_sha(path)!=checksum:
                raise ValueError(f'payload SHA-256 differs: {path}')
    return dict(path=str(root),model=model,payload_files=observed[0],payload_bytes=observed[1],
                required_copy_bytes=total_bytes,path_size_mtime_sha256=observed[2],
                selected_metadata_sha256=observed[3],complete_sha256=complete_hash,
                payload_content_verified=verify_payload)


def destination(model):
    target = Path(ARTIFACTS[model]['D'])
    return target,target.with_name(f'.{target.name}.v6-partial')


def decode_inventory():
    report = {}
    for model in PINNED:
        target, staging = destination(model)
        if target.resolve()!=target or staging.resolve()!=staging:
            raise ValueError('Decode Store destination traverses a linked path')
        parent = target.parent
        while not parent.exists():
            parent = parent.parent
        if not parent.is_dir():
            raise ValueError(f'Decode artifact ancestor is not a directory: {parent}')
        capacity = os.statvfs(parent)
        writable = os.access(parent,os.W_OK|os.X_OK)
        ready = inventory(target,model) if target.exists() else None
        report[model] = dict(target=str(target),staging=str(staging),staging_exists=staging.exists(),
                             available_bytes=capacity.f_bavail*capacity.f_frsize,
                             writable_existing_ancestor=str(parent) if writable else None,
                             permission_blocker=None if writable or ready else str(parent),verified_target=ready)
    return dict(targets=report,existing_local_v4=inventory(V4_LOCAL,'D'))


def plan():
    inputs = {model:inventory(Path(ARTIFACTS[model]['P']),model) for model in PINNED}
    fetch = ['python3','-B',str(Path(__file__).resolve()),'_decode-inventory']
    decode = json.loads(subprocess.check_output(D_SSH+[shlex.join(fetch)],timeout=30))
    copies = {}
    for model, target in decode['targets'].items():
        resource = inputs[model] if model=='G' else decode['existing_local_v4']
        if target['verified_target'] is not None:
            copies[model] = target | dict(reuse=True)
            continue
        output = target['staging']+'/'
        if model=='G':
            output = D_HOST+':'+output
        opts = ['rsync','--archive','--numeric-ids','--modify-window=-1','--partial']
        if model=='G':
            opts += ['--rsh',shlex.join(D_SSH[:-1])]
        copies[model] = target | dict(source=resource['path'], source_host='@@P_HOST@@' if model=='G' else '@@D_HOST@@',
                                      required_copy_bytes=resource['required_copy_bytes'],
                                      enough_bytes_for_new_stage=target['available_bytes']>=resource['required_copy_bytes'],
                                      rsync_argv=opts+[resource['path']+'/',output])
    return dict(scope='read_only_metadata',gate='B2 K/G/D closures and S1/S2/S3 accepted before copying',
                source_inventory=inputs,decode_local_v4=decode['existing_local_v4'],copies=copies)


def main():
    parser = ArgumentParser(description=__doc__)
    modes = parser.add_subparsers(dest='mode',required=True)
    modes.add_parser('plan')
    modes.add_parser('_decode-inventory',help='internal read-only peer inventory')
    verification = modes.add_parser('verify',help='check the staged or final artifact on Decode')
    verification.add_argument('model',choices=PINNED)
    verification.add_argument('--staging',action='store_true')
    verification.add_argument('--payload',action='store_true',help='read all payload bytes to verify manifest SHA-256')
    args = parser.parse_args()
    role = ROLES[socket.gethostname().split('.')[0]]
    if args.mode=='plan' and role=='P':
        result = plan()
    elif args.mode=='_decode-inventory' and role=='D':
        result = decode_inventory()
    elif args.mode=='verify' and role=='D':
        target, staging = destination(args.model)
        result = inventory(staging if args.staging else target,args.model,args.payload)
    else:
        parser.error('run plan on Prefill and verification on Decode')
    print(json.dumps(result,indent=2))


if __name__=='__main__':
    main()
