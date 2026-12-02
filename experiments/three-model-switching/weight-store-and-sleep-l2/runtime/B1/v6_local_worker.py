"""Host-local v6 worker lifecycle. Plan is safe before the GPU handoff."""
from argparse import ArgumentParser
import json
import os
from pathlib import Path
import re
import socket
import subprocess
import time
from urllib.error import URLError
from urllib.request import Request, build_opener, ProxyHandler

from v6_plan import BASE, IP, LOCAL, MATRIX, NODES, RUN, digest, make_plan, read
from v6_worker_command import command
from v7_phase_a import B1_PLAN_RE, formal_worker_options, locked_b2_sequence
from pd_cold_timing import read_timings
from sample_memory import b1_memory_policy, check_b1_memory, docker_scope, register_b1_container, scope_populated, use_available_floor

HANDOFF = Path('@@PROJECTS_ROOT@@/prism-pd-1p1d/receipts/handoff-to-sllm.json')
OPEN = build_opener(ProxyHandler({}))


def save(path, data):
    with path.open('x') as stream:
        json.dump(data, stream, sort_keys=True, indent=2)
        stream.write('\n')


def plan(run_id, sequence, role, closure, **options):
    baseline = run_id.split('-')[2]
    return make_plan(read(MATRIX), sequence, role, run_id, baseline, closure, **options)


def gated(admission, run_id, role, *, stopping=False):
    if admission.get('protocol') != 'v6' or admission.get('run_id') != run_id:
        raise ValueError('GPU admission receipt is absent or belongs to another run')
    if stopping:
        return
    formal_worker_options(run_id, admission)
    if admission.get('matrix_sha256') != digest(MATRIX):
        raise ValueError('GPU admission used a different protocol matrix')
    takeover = admission.get('handoff')
    if takeover == 'prism':
        if not HANDOFF.is_file() or digest(HANDOFF) != admission.get('handoff_sha256'):
            raise PermissionError('Prism handoff receipt is absent or changed')
    elif takeover != 'explicit_user_handoff' or not admission.get('handoff_message'):
        raise PermissionError('a recorded Prism handoff or user release is required')
    both = admission.get('nodes', {})
    now = time.time()
    if set(both) != {'P','D'} or not now < admission['deadline_wall']:
        raise ValueError('both bookings and an active deadline are required')
    for node,d in both.items():
        if (d.get('ip') != IP[node] or not d.get('booking_id')
                or not d['booking_start_wall'] <= now < admission['deadline_wall'] <= d['booking_end_wall']
                or d.get('initial_memory_mib') != [0]*8 or d.get('initial_compute_pids') != []
                or len(d.get('gpu_uuids',[])) != 8 or len(set(d['gpu_uuids'])) != 8):
            raise ValueError(f'{node} lacks a matching booking or eight-card idle receipt')
    if not admission.get('user_notified_before_gpu'):
        raise ValueError('occupancy notice is missing')


def docker_env(role):
    env = os.environ.copy()
    if role == 'D':
        # D 端只使用专用 socket，避免隐式连接写入 brick0 的默认 daemon。
        base = Path('@@VOLUME_1@@@@ACCOUNT_SUFFIX@@/pd-1p1d-baselines/docker')
        endpoint = base/'docker.sock'
        if not endpoint.is_socket() or endpoint.resolve(strict=True) != endpoint:
            raise ValueError(f'D dedicated Docker socket is missing or redirected: {endpoint}')
        env.pop('DOCKER_CONTEXT', None)
        env['DOCKER_HOST'] = f'unix://{endpoint}'
    root = subprocess.check_output(['docker','info','--format','{{.DockerRootDir}}'],
                                   text=True,env=env,timeout=12).strip()
    if role == 'D' and Path(root).resolve(strict=True) != base/'data-v7':
        raise ValueError(f'D Docker root differs from the dedicated brick1 data root: {root}')
    return env, root


def start(spec, worker_path, admission, output, mode):
    role, model = spec['role'],spec['model']
    started = time.monotonic_ns()
    started_wall = time.time_ns()
    end = admission['deadline_wall']
    name = spec['engine']['kv_transfer_config']['engine_id']
    run_id = admission['run_id']
    v7_cache = run_id.startswith('PD-V6-B2-V7A-') or locked_b2_sequence(run_id) or B1_PLAN_RE.fullmatch(run_id)
    peer = f'{run_id}-{"D" if role == "P" else "P"}-{model}'
    env, data_root = docker_env(role)
    run = output.parents[2]
    control = output.parents[1]/'control'
    if not control.is_dir():
        raise ValueError('the worker control directory must be prepared first')
    api_key = (run/'api-key').read_text().strip()
    if not api_key:
        raise ValueError('missing API key')
    if role == 'P' and not (run/'lmcache-fd/kv.sock').is_socket():
        raise ValueError('P worker requires the resident LMCache IPC socket')
    env['VLLM_API_KEY'] = api_key

    def docker(argv, timeout=45):
        return subprocess.check_output(argv, text=True, env=env, timeout=timeout).strip()

    if v7_cache:
        from v7_phase_a import provision
        from v7_prepare import cache_snapshot
        mount, = spec['mounts_rw']
        cache = Path(provision(role, mount, model))
        save(output/'jit-cache-before-start.json', cache_snapshot(cache))
    argv = command(worker_path, run_id=run_id, uuids=admission['nodes'][role]['gpu_uuids'], deadline_wall=end)
    got_image = docker(['docker','image','inspect','-f','{{.Id}}',spec['image_id']],12)
    if got_image != spec['image_id']:
        raise ValueError('image identity differs from the plan')
    cid = docker(argv)
    with (output/'container-id').open('x') as stream:
        stream.write(cid+'\n')
    save(output/'launch.json',dict(run_id=run_id,role=role,mode=mode,argv=argv,container_id=cid,
                                  docker_root=data_root,started_ns=started))
    try:
        opts = json.loads(docker(['docker','inspect','-f','{{json .HostConfig.LogConfig}}',cid]))
        if opts.get('Type') != 'json-file' or opts.get('Config') != {'max-size':'100m','max-file':'3'}:
            raise ValueError('Docker did not apply v6 log rotation')
        if use_available_floor(run_id):
            verified = owned_container(role, model, run_id, output)
            if verified[0] != cid:
                raise ValueError('worker container identity differs before start')
            register_b1_container(run, f'worker-{model}', cid)
        check_b1_memory(run_id)
        docker(['docker','start',cid])
        url = f'http://{spec["engine"]["host"]}:{spec["engine"]["port"]}/v1/models'
        ready = False
        while time.time() < end:
            check_b1_memory(run_id)
            if b1_memory_policy(run_id):
                scope = docker_scope(cid)
                if not scope.is_dir() or not scope_populated(scope):
                    raise RuntimeError('B1 model container scope became inactive before serving')
            elif docker(['docker','inspect','-f','{{.State.Running}}',cid],12) != 'true':
                raise RuntimeError('v6 model container exited before serving')
            try:
                req = Request(url,headers={'Authorization':f'Bearer {api_key}'})
                with OPEN.open(req,timeout=2) as response:
                    names = [m['id'] for m in json.load(response)['data']]
                ready = any(m in names for m in spec['engine']['served_model_name'])
            except URLError:
                pass
            if ready and (control/'engine.sock').is_socket():
                break
            time.sleep(1)
        else:
            raise TimeoutError('v6 model startup deadline')
        finished = time.monotonic_ns()
        finished_wall = time.time_ns()
        if v7_cache:
            save(output/'jit-cache-at-ready.json', cache_snapshot(cache))
        timing_dir = output/'cold-timings'
        timing = read_timings(timing_dir)
        boot = Path('/proc/sys/kernel/random/boot_id').read_text().strip()
        if (timing['engine_id'], timing['boot_id']) != (name, boot) or any(
            not started <= phase['begin_ns'] <= phase['end_ns'] <= finished
            for phase in timing['phases'].values()
        ):
            raise ValueError('cold timing is not bound to this worker and host monotonic window')
        files = {p.name:digest(p) for p in sorted(timing_dir.glob('rank-*.jsonl'))}
        profile_dir = output/'gpu-probe-timings'
        profile_files = {p.name:digest(p) for p in sorted(profile_dir.glob('rank-*.jsonl'))}
        profile = None
        profile_error = None
        try:
            profile = read_timings(profile_dir, phases=('gpu_memory_probe',))
            phase = profile['phases']['gpu_memory_probe']
            if ((profile['engine_id'], profile['boot_id']) != (name, boot)
                    or not started <= phase['begin_ns'] <= phase['end_ns'] <= finished):
                raise ValueError('GPU memory probe is outside the bound Worker startup')
        except (ValueError, OSError) as error:
            profile = None
            profile_error = str(error)
        store = None
        if mode=='store' and B1_PLAN_RE.fullmatch(run_id):
            from v7_b1_store_trace import record_trace

            pool_cid = (run/'sidecars/store-container-id').read_text().strip()
            def docker_time(ns):
                seconds, fraction = divmod(ns,10**9)
                return f'{seconds}.{fraction:09d}'

            # 此窗内本节点只有当前 Worker 加载。保留 Store 原生查找及读盘完成日志。
            native = subprocess.check_output(['docker','logs','--timestamps','--since',docker_time(started_wall),
                                              '--until',docker_time(finished_wall),pool_cid], env=env,
                                             text=True,stderr=subprocess.STDOUT,timeout=45)
            store = record_trace(native,output/'store-start.log',model,cid,pool_cid)
        return dict(ok=True,receipt=dict(role=role, stage='started', epoch=0, engine_id=name,
                    peer_engine_id=peer, started_ns=started,finished_ns=finished,container_id=cid,
                    cold_timing=timing, cold_timing_directory=str(timing_dir),cold_timing_sha256=files,
                    gpu_memory_probe=profile, gpu_memory_probe_error=profile_error,
                    gpu_memory_probe_directory=str(profile_dir), gpu_memory_probe_sha256=profile_files,
                    **({'store':store} if B1_PLAN_RE.fullmatch(run_id) else {}),
                    gpu_memory_probe_mode=('fixed_kv_bytes' if spec['engine'].get('kv_cache_memory_bytes')
                                           is not None else 'profiled_budget')))
    except BaseException:
        subprocess.run(['docker','stop','-t','20',cid],env=env,timeout=35,check=False)
        raise


def owned_container(role, model, run_id, output, optional=False):
    env, _ = docker_env(role)
    record = output/'container-id'
    name = f'{run_id}-{role}-{model}'
    peer = f'{run_id}-{"D" if role == "P" else "P"}-{model}'
    inspect = ['docker','inspect','-f']
    if record.is_file():
        cid = record.read_text().strip()
    elif optional:
        # 容器可能已创建，但启动命令在写 CID 前被超时终止。
        matches = subprocess.check_output(['docker','ps','-a','--no-trunc',
            '--filter',f'name=^/{name}$','--filter',f'label=pd.run={run_id}',
            '--format','{{.ID}}'], env=env,text=True,timeout=12).splitlines()
        if not matches:
            return None,name,peer,env
        cid, = matches
    else:
        raise FileNotFoundError(record)
    if not re.fullmatch(r'[a-f0-9]{64}',cid):
        raise ValueError('invalid run container ID')
    owner = subprocess.check_output(inspect+['{{index .Config.Labels "pd.run"}} {{.Name}}',cid],
                                    env=env,text=True,timeout=12).strip()
    if owner != f'{run_id} /{name}':
        raise ValueError('the requested container is owned by another run')
    return cid,name,peer,env


def trace(role, model, run_id, output, since, request_id, native_request_id):
    if not since or not request_id or not native_request_id:
        raise ValueError('bounded trace and both request IDs are required')
    cid,_,_,env=owned_container(role,model,run_id,output)
    raw=subprocess.check_output(['docker','logs','--since',str(since),cid],env=env,text=True,
                                timeout=20,stderr=subprocess.STDOUT)
    lines=[line for line in raw.splitlines() if request_id in line or native_request_id in line]
    return dict(ok=True,container_id=cid,log='\n'.join(lines))


def stop(role, model, run_id, output, *, optional=False):
    started = time.monotonic_ns()
    cid,name,peer,env=owned_container(role,model,run_id,output,optional)
    if cid is None:
        return dict(ok=True,container_absent=True)
    output.mkdir(mode=0o700,parents=True,exist_ok=True)
    inspect = ['docker','inspect','-f']
    # Kimi/V4 Prefill teardown can exceed the previous Docker stop timeout.
    long_grace = role == 'P' and model == 'K' and run_id.startswith(('PD-V6-B1-V7C-S1-', 'PD-V6-B1-V7C-S2-', 'PD-V6-B1-V7C-S3-'))
    grace = 60 if long_grace else 25
    subprocess.run(['docker','stop','-t',str(grace),cid],env=env,timeout=grace+20,check=True,capture_output=True)
    state = json.loads(subprocess.check_output(inspect+['{{json .State}}',cid],env=env,text=True,timeout=12))
    with (output/'worker.log').open('x') as stream:
        subprocess.run(['docker','logs',cid],env=env,stdout=stream,stderr=subprocess.STDOUT,timeout=30,check=True)
    save(output/'exit.json',state)
    subprocess.run(['docker','rm',cid],env=env,timeout=20,check=True,capture_output=True)
    return dict(ok=True,receipt=dict(role=role, stage='stopped', epoch=0, engine_id=name,peer_engine_id=peer,
                started_ns=started, finished_ns=time.monotonic_ns(), exit_code=state['ExitCode'],gone=True))


def preflight(native):
    from phase1b_lmcache import IMAGE as LMC_IMAGE
    role=native['role']
    env,root=docker_env(role)
    workers=native.get('store_workers',native['workers'])
    blockers=[e for row in workers.values() for e in row['blockers']]
    blockers += native.get('store_sidecar',{}).get('blockers',[])
    if blockers:
        raise ValueError(f'{role} has unresolved launch inputs: {blockers}')
    needed={row['image_id'] for row in workers.values()}
    if role=='P':
        needed.add(LMC_IMAGE)
    if native['baseline']=='B1':
        needed.add(native['store_sidecar']['image_id'])
    got=subprocess.check_output(['docker','image','inspect','-f','{{.Id}}',*sorted(needed)],
                                env=env,text=True,timeout=15).splitlines()
    if sorted(got)!=sorted(needed):
        raise ValueError(f'{role} frozen image list differs')
    return dict(ok=True,role=role,docker_root=root,images=sorted(got))


def main():
    cli=ArgumentParser(description=__doc__)
    cli.add_argument('action',choices=('plan','preflight','start','stop','trace'))
    cli.add_argument('run_id')
    cli.add_argument('sequence',choices=('S1','S2','S3'))
    cli.add_argument('--closure-model',choices=('K','G','D'))
    cli.add_argument('--config-lock',type=Path)
    cli.add_argument('--config-lock-sha256')
    cli.add_argument('--b2-receipts',type=Path)
    cli.add_argument('--model',choices=('K','G','D'))
    cli.add_argument('--mode',choices=('safetensors','store'),default='safetensors')
    cli.add_argument('--step',type=int,choices=range(7))
    cli.add_argument('--if-present', action='store_true')
    cli.add_argument('--since',type=int)
    cli.add_argument('--request-id')
    cli.add_argument('--native-request-id')
    args=cli.parse_args()
    role=NODES[socket.gethostname().split('.')[0]]
    run_id=args.run_id
    if not re.fullmatch(RUN,run_id):
        raise ValueError('invalid v6 run identifier')
    if args.action in ('plan','preflight'):
        native=plan(run_id,args.sequence,role,args.closure_model,config_lock=args.config_lock,
                    config_lock_sha256=args.config_lock_sha256,b2_receipts=args.b2_receipts)
        print(json.dumps(native if args.action=='plan' else preflight(native),indent=2))
        return
    run=LOCAL[role]/'runs'/run_id
    admission=read(run/'gpu-admission.json')
    gated(admission,run_id,role,stopping=args.action=='stop')
    if args.model is None or args.step is None or not run.is_dir() or run.resolve()!=run:
        raise ValueError('owned local run, model and step are required')
    output=run/args.model/'output'/f'{args.step:02d}'
    if args.action=='stop':
        print(json.dumps(stop(role,args.model,run_id,output,optional=args.if_present)))
        return
    if args.action=='trace':
        print(json.dumps(trace(role,args.model,run_id,output,args.since,args.request_id,args.native_request_id)))
        return
    native=plan(run_id,args.sequence,role,args.closure_model,**formal_worker_options(run_id,admission))
    if native['steps'][args.step]['model'] != args.model:
        raise ValueError('requested model differs from the frozen sequence step')
    expected='store' if native['steps'][args.step]['action']=='start_store_new_worker' else 'safetensors'
    if args.mode != expected or native['steps'][args.step]['action']=='wake_checkpoint_same_worker':
        raise ValueError('worker launch mode differs from the frozen sequence step')
    spec=native['store_workers' if args.mode=='store' else 'workers'][args.model]
    (output.parent.parent/'control').mkdir(mode=0o700, parents=True, exist_ok=True)
    output.mkdir(mode=0o700,parents=True,exist_ok=False)
    worker_path=output/'worker.json'
    save(worker_path,spec)
    print(json.dumps(start(spec,worker_path,admission,output,args.mode)))


if __name__=='__main__':
    main()
