"""Guarded, host-local lifecycle for the v6 resident LMCache and weight Store."""
from argparse import ArgumentParser
import json
import os
from pathlib import Path
import re
import socket
import subprocess
import time
from urllib.error import URLError

from phase1b_lmcache import check_pool_receipt, launch_plan
from sample_memory import b1_memory_policy, check_b1_memory, docker_scope, register_b1_container, scope_populated
from v6_local_worker import OPEN, docker_env, gated, plan, save
from v6_plan import LOCAL, NODES, RUN, read
from v6_worker_command import store_command

PORTS = {'lmcache': (18555, 19100), 'store': (8073,)}
LOG_CONFIG = {'Type': 'json-file', 'Config': {'max-size': '100m', 'max-file': '3'}}
STORE_IMAGE = 'sha256:7d6a368950d1685904baf87e86a2aa7f367c381901cf4a475936d03f2674ad6d'
STORE_BINARY = '/opt/sllm-v4/lib/python3.12/site-packages/sllm_store/_checkpoint_store.cpython-312-x86_64-linux-gnu.so'
STORE_BINARY_SHA256 = '18bafcdbe2ee477172b0acd3cd77ad5cab840cbce99baac19d3f7dad24860c89'
STORE_POOL_BYTES = 864 << 30
STORE_BLOCK_BYTES = 32 << 20
STORE_PIN_BASIS = 'fixed_native_constructor_completed'
STORE_PIN_BEGIN = re.compile(
    r'^I\d{8} \d{2}:\d{2}:\d{2}\.\d+\s+(\d+) pinned_memory_pool\.cpp:29\] '
    r'Creating PinnedMemoryPool with (\d+) buffers of (\d+) bytes$')
STORE_PIN_DONE = re.compile(
    r'^I\d{8} \d{2}:\d{2}:\d{2}\.\d+\s+(\d+) checkpoint_store\.cpp:83\] '
    r'Memory pool created with (\d+)GB$')
# 成功 RPC 返回后核验同一容器标准 Python 导入路径上的实际原生文件。
STORE_RPC = """
import json
import grpc
from sllm_store.proto import storage_pb2, storage_pb2_grpc

with grpc.insecure_channel('127.0.0.1:8073') as channel:
    reply = storage_pb2_grpc.StorageStub(channel).GetServerConfig(
        storage_pb2.GetServerConfigRequest(), timeout=3)
    print(json.dumps(dict(mem_pool_size=reply.mem_pool_size, chunk_size=reply.chunk_size)))
"""
STORE_NATIVE_BINARY = """
import hashlib
from importlib.util import find_spec
import json
from pathlib import Path

path = Path(find_spec("sllm_store._checkpoint_store").origin)
print(json.dumps(dict(path=str(path),sha256=hashlib.sha256(path.read_bytes()).hexdigest())))
"""


def service_names(role, baseline):
    if role not in {'P', 'D'} or baseline not in {'B1', 'B2'}:
        raise ValueError('invalid sidecar role or baseline')
    return (('lmcache',) if role == 'P' else ()) + (('store',) if baseline == 'B1' else ())


def docker(args, env, timeout=15):
    result = subprocess.run(['docker', *args], env=env, timeout=timeout, capture_output=True, text=True)
    if result.returncode:
        raise RuntimeError(f'Docker {args[0]} failed ({result.returncode}): {result.stderr.strip()}')
    return result.stdout.strip()


def owned_container(intent, env):
    name = intent['name']
    lines = docker(['ps', '-aq', '--no-trunc', '--filter', f'name=^/{name}$'], env).splitlines()
    if not lines:
        return None
    cid, = lines
    if not re.fullmatch(r'[0-9a-f]{64}', cid):
        raise ValueError(f'invalid Docker container ID for {name}')
    identity = docker(['inspect', '--format',
                       '{{.Name}} {{index .Config.Labels "pd.run"}} '
                       '{{index .Config.Labels "pd.service"}} {{.Image}}', cid], env)
    expected = f'/{name} {intent["run_id"]} {intent["service"]} {intent["image_id"]}'
    if identity != expected or (intent.get('container_id') and cid != intent['container_id']):
        raise ValueError(f'refusing to touch a container with a different identity: {name}')
    return cid


def wait_ready(service, run, cid, env, deadline, argv):
    while time.time() < deadline:
        check_b1_memory(run.name)
        if b1_memory_policy(run.name):
            scope = docker_scope(cid)
            if not scope.is_dir() or not scope_populated(scope):
                raise RuntimeError(f'{service} container scope became inactive before ready')
        elif docker(['inspect', '--format', '{{.State.Running}}', cid], env) != 'true':
            raise RuntimeError(f'{service} container exited before ready')
        try:
            if service == 'lmcache':
                if not (run/'lmcache/physical-pin.json').is_file() or not (run/'lmcache-fd/kv.sock').is_socket():
                    time.sleep(1)
                    continue
                pin = check_pool_receipt(read(run/'lmcache/physical-pin.json'), 813)
                with OPEN.open('http://127.0.0.1:19100/status', timeout=3) as response:
                    status = json.load(response)
                if not status.get('is_healthy'):
                    time.sleep(1)
                    continue
                save(run/'sidecars/lmcache-status.json', status)
                storage = status['storage_manager']
                l1 = (storage['l1_managers']['_default'] if 'l1_managers' in storage
                      else storage['l1_manager'])
                if l1['memory_total_bytes'] != 813 << 30 or l1['memory_used_bytes'] != 0:
                    raise ValueError('LMCache /status did not report a fresh 813 GiB pool')
                with OPEN.open('http://127.0.0.1:19100/metrics', timeout=3) as response:
                    (run/'sidecars/lmcache-initial.prom').write_bytes(response.read())
                return dict(pool_gib=813, registered_pinned_bytes=pin['registered_pinned_bytes'],
                            pin_mode=pin['mode'], status_path='sidecars/lmcache-status.json',
                            pin_path='lmcache/physical-pin.json')
            if b1_memory_policy(run.name):
                # 先等真实端口侦听，避免在 Store 锁页时反复请求 Docker daemon。
                with socket.create_connection(('127.0.0.1', PORTS['store'][0]), timeout=1):
                    pass
            python = argv[argv.index('--entrypoint')+1]
            reply = json.loads(docker(['exec', cid, python, '-B', '-c', STORE_RPC], env, timeout=8))
            save(run/'sidecars/store-config.json', reply)
            if reply != dict(mem_pool_size=STORE_POOL_BYTES, chunk_size=STORE_BLOCK_BYTES):
                raise ValueError('Store RPC returned a different pool or chunk size')
            return dict(pool_gib=864, chunk_bytes=reply['chunk_size'],
                        config_path='sidecars/store-config.json')
        except (URLError, ConnectionError, TimeoutError, subprocess.TimeoutExpired):
            pass
        except RuntimeError as error:
            # 初始化期间 Store 的 gRPC 端口可能尚未监听。
            if service != 'store' or 'StatusCode.UNAVAILABLE' not in str(error):
                raise
        time.sleep(1)
    raise TimeoutError(f'{service} readiness deadline expired')


def store_pin_bytes(ready, run_id, role):
    pin = ready['store_pin']
    cid = ready['container_id']
    if (not re.fullmatch(r'[0-9a-f]{64}', cid) or pin['container_id'] != cid
            or (pin['run_id'], pin['name'], pin['image_id']) !=
            (run_id, f'{run_id}-{role}-store', STORE_IMAGE)
            or pin['native_binary'] != dict(path=STORE_BINARY, sha256=STORE_BINARY_SHA256)
            or pin['basis'] != STORE_PIN_BASIS):
        raise ValueError('Store registration witness identity differs from its ready container')
    begin, done = pin['native_startup']
    first, last = STORE_PIN_BEGIN.fullmatch(begin), STORE_PIN_DONE.fullmatch(done)
    if (not first or not last or first[1] != last[1]
            or (int(first[2]), int(first[3]), int(last[2])) != (27648, STORE_BLOCK_BYTES, 864)
            or pin['configured_pool_bytes'] != STORE_POOL_BYTES or ready['pool_gib'] != 864
            or ready['chunk_bytes'] != STORE_BLOCK_BYTES):
        raise ValueError('Store native constructor does not prove the configured registrations')
    # 固定原生构造器逐块注册，任何 CUDA 注册失败都不会到达池创建成功日志。
    return int(first[2])*int(first[3])


def capture_store_pin(journal, intent, result, env):
    cid = result['container_id']
    logs = subprocess.run(['docker','logs','--tail','200',cid], env=env, timeout=15,
                          stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, check=True).stdout
    (journal/'store-pin-startup.log').write_text(logs)
    markers = [line for line in logs.splitlines() if STORE_PIN_BEGIN.fullmatch(line) or STORE_PIN_DONE.fullmatch(line)]
    if len(markers) != 2 or 'cudaHostRegister failed' in logs:
        raise ValueError('Store startup logs do not prove one successful native registration pass')
    argv = intent['argv']
    python = argv[argv.index('--entrypoint')+1]
    binary = json.loads(docker(['exec',cid,python,'-B','-c',STORE_NATIVE_BINARY],env,timeout=8))
    return dict(container_id=cid, run_id=intent['run_id'], name=intent['name'], image_id=intent['image_id'],
                native_binary=binary, native_startup=markers,
                configured_pool_bytes=result['pool_gib']<<30, basis=STORE_PIN_BASIS)


def stop_one(run, service, env):
    journal = run/'sidecars'
    path = journal/f'{service}-intent.json'
    if not path.exists():
        return dict(gone=True, created=False)
    intent = read(path)
    cid_file = journal/f'{service}-container-id'
    if cid_file.exists():
        intent['container_id'] = cid_file.read_text().strip()
    cid = owned_container(intent, env)
    if cid is None:
        return dict(gone=True, created=cid_file.exists(), state_preserved=(journal/f'{service}-exit.json').exists())

    delayed_exit = None
    try:
        docker(['stop', '-t', '30', cid], env, timeout=45)
    except (RuntimeError, subprocess.TimeoutExpired) as error:
        if service != 'store':
            raise
        # 864 GiB 锁页的驱动回收可能晚于 Docker stop；保留报错并等待同一容器退出。
        error_path = journal/f'{service}-stop-command-error.json'
        if not error_path.exists():
            save(error_path, dict(container_id=cid, error=str(error)))
        delayed_exit = int(docker(['wait', cid], env, timeout=45))
    state = json.loads(docker(['inspect', '--format', '{{json .State}}', cid], env))
    if state.get('Running') is not False:
        raise RuntimeError(f'{service} remained active after stop')
    if delayed_exit is not None and (state.get('Pid'), state.get('Status'), state.get('ExitCode')) != (0, 'exited', delayed_exit):
        raise RuntimeError(f'{service} stop and exit state disagree')
    exit_path = journal/f'{service}-exit.json'
    if not exit_path.exists():
        save(exit_path, state)
    log_path = journal/f'{service}.log'
    if not log_path.exists():
        staging = journal/f'{service}-log-{time.monotonic_ns()}.pending'
        with staging.open('x') as out:
            subprocess.run(['docker','logs',cid], env=env, stdout=out, stderr=subprocess.STDOUT, timeout=30, check=True)
        staging.replace(log_path)
    docker(['rm', cid], env)
    result = dict(gone=True, created=True, container_id=cid, exit_code=state['ExitCode'])
    save(journal/f'{service}-stopped.json', result)
    return result


def start_one(run, role, service, argv, env, docker_root, deadline):
    journal = run/'sidecars'
    name = argv[argv.index('--name')+1]
    image = next(x for x in argv if re.fullmatch(r'sha256:[0-9a-f]{64}', x))
    intent = dict(run_id=run.name, service=service, name=name, image_id=image, argv=argv,
                  docker_root=docker_root, started_ns=time.monotonic_ns())
    if owned_container(intent, env) is not None:
        raise ValueError(f'{name} already exists')
    for port in PORTS[service]:
        with socket.socket() as sock:
            sock.setsockopt(socket.SOL_SOCKET,socket.SO_REUSEADDR,1)
            sock.bind(('127.0.0.1',port))
    if docker(['image','inspect','-f','{{.Id}}',image],env) != image:
        raise ValueError(f'{service} image identity differs from the plan')
    # 先记录启动意图。若 create 响应中断，清理仍可用标签定位本轮容器。
    save(journal/f'{service}-intent.json', intent)
    cid = docker(argv[1:], env, timeout=90)
    if not re.fullmatch(r'[0-9a-f]{64}', cid):
        raise ValueError(f'{service} Docker create did not return a container ID')
    (journal/f'{service}-container-id').write_text(cid+'\n')
    if owned_container(intent|{'container_id':cid},env) != cid:
        raise ValueError(f'{service} created container identity differs')
    config = json.loads(docker(['inspect','--format','{{json .HostConfig.LogConfig}}',cid],env))
    save(journal/f'{service}-log-config.json', config)
    if config != LOG_CONFIG:
        raise ValueError(f'{service} did not apply v6 log rotation')
    register_b1_container(run, service, cid)
    check_b1_memory(run.name)
    docker(['start',cid],env,timeout=90)
    readiness = wait_ready(service,run,cid,env,deadline,argv)
    result = dict(readiness,container_id=cid,started_ns=intent['started_ns'],ready_ns=time.monotonic_ns())
    if service == 'store':
        result['store_pin'] = capture_store_pin(journal,intent,result,env)
        store_pin_bytes(result,run.name,role)
    save(journal/f'{service}-ready.json',result)
    return result



def interleave_lmcache(argv):
    command = argv.copy()
    entry = command.index('--entrypoint') + 1
    assert command[entry] == '/usr/bin/python3'
    command[entry] = '/usr/bin/numactl'
    image = next(v for v in command if re.fullmatch(r'sha256:[0-9a-f]{64}', v))
    command[command.index(image):command.index(image)] = ['--cap-add', 'SYS_NICE']
    i = command.index(image)+1
    command[i:i] = ['--interleave=0,1', '/usr/bin/python3']
    stock = 'type=bind,src=@@PROJECTS_ROOT@@/pd-1p1d-baselines/phase1b_lmcache.py,dst=/pd1b.py,readonly'
    witness = Path(__file__).resolve().with_name('pool-observe.py')
    command[command.index(stock)] = f'type=bind,src={witness},dst=/pd1b.py,readonly'
    return command


def verify_lmcache_interleave(run, ready, env):
    # 记录本次 813 GiB 池的真实驻留和两节点匿名页分布。
    pages = read(run/'lmcache/numa-pool-pages.json')
    drive = ['inspect','--format','{{.State.Pid}}',ready['container_id']]
    pid = int(docker(drive,env))
    proc = Path(f'/proc/{pid}')
    cgroup = next(line[3:] for line in (proc/'cgroup').read_text().splitlines() if line.startswith('0::'))
    root = Path('/sys/fs/cgroup')/cgroup.lstrip('/')
    mems = (root/'cpuset.mems.effective').read_text().strip()
    numa = (root/'memory.numa_stat').read_text()
    anon = next(line for line in numa.splitlines() if line.startswith('anon '))
    nodes = {k:int(v) for k,v in (field.split('=') for field in anon.split()[1:])}
    interleaved = [line for line in (proc/'numa_maps').read_text().splitlines() if ' interleave:0-1 ' in line]
    if (pages['bytes'] != 813 << 30 or pages['resident_bytes'] != pages['bytes']
            or pages['registered_pinned_bytes'] != 0 or ready['pin_mode'] != 'anonymous_fallback'
            or mems != '0-1' or not interleaved or not all(nodes.get(f'N{i}',0)>0 for i in (0,1))):
        raise ValueError('813 GiB interleaved LMCache witness differs from the approved configuration')
    out = run/'sidecars/lmcache-numa-ready.json'
    save(out,dict(pid=pid,pool_pages=pages,cpuset_mems_effective=mems,memory_numa_stat=numa,
                  anon_by_node_bytes=nodes,interleaved_vma_count=len(interleaved),
                  first_interleaved_vma=interleaved[0]))
    return dict(numa_path='sidecars/lmcache-numa-ready.json', anon_by_node_bytes=nodes)


def compute_release_witness(role, run, admission):
    # Attribute every active compute process to this run's admitted resident sidecars.
    begun = time.monotonic_ns()
    scopes = {}
    for service in service_names(role, 'B1'):
        journal = run/'sidecars'
        ready = read(journal/f'{service}-ready.json')
        intent = read(journal/f'{service}-intent.json')
        cid = ready['container_id']
        if (intent['run_id'], intent['service']) != (run.name, service):
            raise ValueError('invalid resident sidecar identity for release')
        scope = docker_scope(cid)
        if not scope_populated(scope):
            raise ValueError('resident sidecar scope became inactive')
        scopes['/system.slice/'+scope.name] = service
    expected = set(admission['nodes'][role]['gpu_uuids'])
    raw = subprocess.check_output(['nvidia-smi', '--query-compute-apps=gpu_uuid,pid,used_gpu_memory',
                                   '--format=csv,noheader,nounits'], text=True, timeout=8)
    apps = []
    for line in raw.splitlines():
        gpu, raw_pid, raw_memory = (field.strip() for field in line.split(','))
        pid, memory = int(raw_pid), int(raw_memory)
        if gpu not in expected or pid <= 0 or memory < 0:
            raise ValueError('unexpected GPU process inventory')
        try:
            cgroup, = (line[3:] for line in Path(f'/proc/{pid}/cgroup').read_text().splitlines()
                       if line.startswith('0::'))
        except FileNotFoundError:
            cgroup = None
        apps.append(dict(gpu_uuid=gpu,pid=pid,memory_mib=memory,cgroup=cgroup,
                         resident_service=scopes.get(cgroup)))
    kv = None
    if role == 'P':
        with OPEN.open('http://127.0.0.1:19100/status', timeout=4) as response:
            status = json.load(response)
        kv = {key:status[key] for key in ('is_healthy','registered_gpu_ids','cache_context_meta','active_sessions')}
        kv['tracked_instances'] = status['worker_liveness']['tracked_instances']
    return dict(ok=True, role=role, run_id=run.name, begin_ns=begun, end_ns=time.monotonic_ns(),
                compute=apps, allowed_scopes=scopes, lmcache=kv)


def released_store_workers(witnesses, run_id, expected_gpus):
    if set(witnesses) != {'P', 'D'}:
        return False
    for role, witness in witnesses.items():
        if (witness.get('ok'), witness.get('role'), witness.get('run_id')) != (True, role, run_id):
            return False
        scopes = witness['allowed_scopes']
        if (set(scopes.values()) != set(service_names(role, 'B1'))
                or not all(re.fullmatch(r'/system.slice/docker-[a-f0-9]{64}\.scope', c) for c in scopes)):
            return False
        seen = set()
        for app in witness['compute']:
            key = app['gpu_uuid'], app['pid']
            if key in seen:
                return False
            seen.add(key)
            if (app['gpu_uuid'] not in expected_gpus[role] or app['pid'] <= 0 or app['memory_mib'] < 0
                    or app['cgroup'] not in scopes or app['resident_service'] != scopes[app['cgroup']]):
                return False
        expected_kv = dict(is_healthy=True,registered_gpu_ids=[],cache_context_meta={},active_sessions=0,
                           tracked_instances=0) if role=='P' else None
        if witness['lmcache'] != expected_kv:
            return False
    return True


def operate(action, role, run, sequence, closure=None):
    run_id = run.name
    baseline = run_id.split('-')[2]
    names = service_names(role, baseline)
    empty = dict(ok=True, action=action, role=role, services={})
    if not names or (action=='stop' and not (run/'sidecars').exists()):
        return empty
    if not run.is_dir() or run.resolve()!=run:
        raise ValueError('expected an owned local run directory')
    admission = read(run/'gpu-admission.json')
    gated(admission,run_id,role,stopping=action=='stop')
    if action=='release-inventory':
        if baseline != 'B1':
            raise ValueError('resident sidecar ownership gate is B1 only')
        return compute_release_witness(role,run,admission)
    env, root = docker_env(role)
    if action=='stop':
        errors = {}
        for name in reversed(names):
            try:
                empty['services'][name] = stop_one(run,name,env)
            except Exception as error:
                errors[name] = str(error)
        if errors:
            return empty | dict(ok=False,errors=errors)
        return empty

    uuids = admission['nodes'][role]['gpu_uuids']
    commands = {}
    if 'lmcache' in names:
        lmc = launch_plan(run_id,uuids,pool_gib=813)
        commands['lmcache'] = interleave_lmcache(lmc['argv'])
    if 'store' in names:
        from v7_phase_a import formal_worker_options
        options = formal_worker_options(run_id,admission)
        spec = plan(run_id,sequence,role,closure,**options)['store_sidecar']
        commands['store'] = store_command(spec,run_id,uuids)
    (run/'sidecars').mkdir(mode=0o700)
    if 'lmcache' in names:
        for directory in lmc['required_directories']:
            Path(directory).mkdir(mode=0o700)
    attempted = []
    try:
        for name in names:
            attempted.append(name)
            empty['services'][name] = start_one(run,role,name,commands[name],env,root,admission['deadline_wall'])
            if name == 'lmcache':
                empty['services'][name].update(verify_lmcache_interleave(run,empty['services'][name],env))
    except BaseException as error:
        rollback = {}
        for name in reversed(attempted):
            try:
                rollback[name] = stop_one(run,name,env)
            except Exception as cleanup_error:
                rollback[name] = dict(error=str(cleanup_error))
        failed = empty | dict(ok=False,error=str(error),rollback=rollback)
        save(run/'sidecars/start-failure.json',failed)
        return failed
    return empty


def main():
    cli = ArgumentParser(description=__doc__)
    cli.add_argument('action', choices=('start','stop','release-inventory'))
    cli.add_argument('run_id')
    cli.add_argument('sequence', choices=('S1','S2','S3'))
    cli.add_argument('--closure-model', choices=('K','G','D'))
    args = cli.parse_args()
    role = NODES[socket.gethostname().split('.')[0]]
    os.umask(0o077)
    try:
        if not re.fullmatch(RUN,args.run_id):
            raise ValueError('invalid v6 run identifier')
        result = operate(args.action,role,LOCAL[role]/'runs'/args.run_id,args.sequence,args.closure_model)
    except Exception as error:
        result = dict(ok=False,action=args.action,role=role,error=str(error))
    print(json.dumps(result))
    raise SystemExit(not result['ok'])


if __name__=='__main__':
    main()
