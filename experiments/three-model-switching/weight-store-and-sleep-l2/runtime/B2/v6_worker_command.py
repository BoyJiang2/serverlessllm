"""Render the device-free import or native runtime worker command."""
from argparse import ArgumentParser
import json
from pathlib import Path
import re
import time

from v6_plan import BASE, LOCAL, RUN, read

UUID = r'GPU-[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}'
LOG = ['--log-driver', 'json-file', '--log-opt', 'max-size=100m', '--log-opt', 'max-file=3']


def command(worker_path, *, run_id=None, uuids=None, deadline_wall=None):
    spec = read(worker_path)
    role, model = spec['role'], spec['model']
    if spec['blockers']:
        raise ValueError(f'{role}/{model}: {spec["blockers"]}')
    runtime = run_id is not None
    docker = spec['docker']
    env = spec['environment'].copy()
    env.update(NVIDIA_VISIBLE_DEVICES='void', CUDA_VISIBLE_DEVICES='')
    argv = ['docker', 'create' if runtime else 'run', '--pull=never', '--user', docker['user'], *LOG,
            '--read-only', '--tmpfs', '/tmp:rw,exec,mode=1777,size=8g',
            '--entrypoint', spec['python']]
    if runtime:
        if not re.fullmatch(RUN, run_id) or uuids is None or len(set(uuids)) != 8 or len(uuids) != 8 or not all(re.fullmatch(UUID, v) for v in uuids):
            raise ValueError('a bound v6 run and eight ordered UUIDs are required')
        expected_name = f'{run_id}-{role}-{model}'
        if spec['engine']['kv_transfer_config']['engine_id'] != expected_name:
            raise ValueError('worker plan engine ID differs from runtime container identity')
        local = LOCAL[role] / 'runs' / run_id
        name = expected_name
        nofile = docker.get('nofile','8192:8192')
        argv += ['--name', name, '--label', f'pd.run={run_id}', '--label', f'pd.service=worker-{model}',
                 '--network', docker['network'], '--ipc', docker['ipc'], '--cpus', str(docker['cpus']),
                 '--memory', docker['memory'], '--ulimit', f'memlock={docker["memlock"].removeprefix("memlock=")}',
                 '--ulimit', f'nofile={nofile}', '--cap-add', 'IPC_LOCK',
                 '--gpus', f'"device={",".join(uuids)}"', '-e', 'VLLM_API_KEY']
        rdma_nodes = ['rdma_cm', 'uverbs1']
        if (model == 'D' or (model == 'G' and env.get('PD_GLM53_UCX_FOUR_RAILS') == '1')
                or (model == 'K' and env.get('PD_KIMI_V7_FOUR_RAILS') == '1')):
            rdma_nodes += ['uverbs2', 'uverbs3', 'uverbs4']
        argv += [arg for node in rdma_nodes for arg in ('--device', f'/dev/infiniband/{node}')]
        argv += ['-v', f'{worker_path.resolve().parent}:/output', '-v', f'{local}/{model}/control:/pd-run/control']
        if role == 'P':
            argv += ['-v', f'{local}/lmcache-fd:/joint-ipc']
        env.update(NVIDIA_VISIBLE_DEVICES=','.join(uuids), CUDA_VISIBLE_DEVICES='0,1,2,3,4,5,6,7',
                   CUDA_DEVICE_ORDER='PCI_BUS_ID')
        if 'deadline_env' in spec:
            remaining = (deadline_wall or 0) - time.time()
            if remaining <= 0:
                raise ValueError('Store loader requires the run wall deadline')
            # 每台节点用自己的 CLOCK_MONOTONIC 转换控制面提供的墙钟截止时间。
            env[spec['deadline_env']] = str(time.monotonic_ns() + int(remaining*1e9))
    else:
        if uuids:
            raise ValueError('CPU import accepts no GPU list')
        argv += ['--rm','--runtime','runc','--network','none','--cpus','2','--memory','6g',
                 '--tmpfs','/output:rw,exec,mode=1777,size=1g']
    for mount in spec.get('mounts_rw', []):
        source = mount['source']
        prefix = f"{LOCAL[role].as_posix()}/persistent-jit-cache/{model}/"
        key = source.removeprefix(prefix)
        if not source.startswith(prefix) or not re.fullmatch(r'[0-9a-f]{20}', key) or mount['target'] != '/pd-jit':
            raise ValueError('invalid persistent JIT mount for this role/model')
        if runtime:
            # --mount 要求目录已存在，不让 Docker 静默创建 root 属主目录。
            argv += ['--mount', f'type=bind,source={source},target=/pd-jit']
        else:
            argv += ['--tmpfs', '/pd-jit:rw,exec,mode=1777,size=512m']
    for name,value in env.items():
        argv.extend(['-e', f'{name}={value}'])
    argv += ['-v', f'{BASE}/v6_worker_entry.py:/pd-worker-entry.py:ro',
             '-v', f'{worker_path.resolve()}:/pd-worker.json:ro']
    for m in spec['mounts_ro']:
        if not runtime and m['source'] == spec['checkpoint']:
            continue
        argv += ['-v', f'{m["source"]}:{m["target"]}:ro']
    argv += [spec['image_id'], '-B', '/pd-worker-entry.py']
    return argv if runtime else argv + ['--check']


def store_command(spec, run_id, uuids):
    role = spec['role']
    if spec['blockers'] or not re.fullmatch(RUN, run_id) or not run_id.startswith('PD-V6-B1-'):
        raise ValueError(f'Store sidecar is not ready: {spec["blockers"]}')
    if len(uuids) != 8 or len(set(uuids)) != 8 or not all(re.fullmatch(UUID,v) for v in uuids):
        raise ValueError('Store sidecar requires eight ordered local GPU UUIDs')
    conf = spec['docker']
    argv = ['docker','create','--pull=never','--name',f'{run_id}-{role}-store',
            '--label',f'pd.run={run_id}','--label','pd.service=store',*LOG,
            '--ulimit',f'memlock={conf["memlock"]}','--entrypoint',spec['python'],
            '--gpus',f'"device={",".join(uuids)}"', '--read-only',
            '--tmpfs','/tmp:rw,exec,mode=1777,size=1g']
    for key in ('network','ipc','pid','cpus','memory','memory_swap','user','pids_limit','stop_signal'):
        argv.extend(['--'+key.replace('_','-'),str(conf[key])])
    env = spec['environment'] | dict(NVIDIA_VISIBLE_DEVICES=','.join(uuids),
                                     CUDA_VISIBLE_DEVICES='0,1,2,3,4,5,6,7', CUDA_DEVICE_ORDER='PCI_BUS_ID')
    for key,value in env.items():
        argv.extend(['-e',f'{key}={value}'])
    for mount in spec['mounts_ro']:
        argv.extend(['-v',f'{mount["source"]}:{mount["target"]}:ro'])
    return argv+[spec['image_id'],*spec['engine_argv']]


if __name__ == '__main__':
    cli = ArgumentParser(description=__doc__)
    cli.add_argument('worker', type=Path)
    cli.add_argument('--run-id')
    cli.add_argument('--deadline-wall',type=int)
    cli.add_argument('--gpu-uuids', nargs=8)
    args = cli.parse_args()
    print(json.dumps(command(args.worker, run_id=args.run_id, uuids=args.gpu_uuids, deadline_wall=args.deadline_wall)))
