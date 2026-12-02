"""Reuse the qualified V11 GLM-5.1 profile with the mixed smoke's services."""

import functools
import hashlib
import importlib.util
import json
import subprocess
import sys
import time
from pathlib import Path

from run_native_pair import BASE, call, write


MQ_PORT = 18555
HTTP_PORT = 19100
L1_GIB = 16
SITE = Path('@@VOLUME_1@@@@ACCOUNT_SUFFIX@@/lmcache055-v11hma-site')
DEPS = SITE.with_name('lmcache-site')
INPUT = BASE / 'v7/candidates-v2/glm-input.json'
RUNNER = BASE / 'v11/v11_run.py'
BACKEND = BASE / 'v11-large-pool-20261113/v11_backend.py'
CONNECTOR = 'lmcache.integration.vllm.lmcache_mp_connector'
SOURCE_PINS = {
    RUNNER: 'f1f6638d3101957ef720eaac4886277724f7d6512618f9ee601408f6918df12b',
    BACKEND: 'a683a40b12f8cf4ef1f36c2556eb1c1943a57df77d38c76332c7b93a1a8c7adf',
    INPUT: '18b391e74eeb22650ba9ff4b979b02f86df2b2efab34377927d262ec5606c889',
    INPUT.with_name('profiles.json'): 'b956107b0bd7f33a070d325d6470ce299283ab6449b7d6c35022a6573cb8e0fe',
    BASE / 'v7/v7_backend.py': '2f3389c1748fc94bcec839bc23dd5364bcebd402aa0083a40d30994f315c4ec9',
    SITE / 'lmcache/integration/vllm/kv_cache_group_edits.py':
        'aa9715f8fa22eb45a7fb6d89f0c2e3fcdedc258797ea2be0b9cdd5df602e8a85',
    SITE / 'lmcache/integration/vllm/vllm_multi_process_adapter.py':
        '86183d4733bdea2d809592359cb49645068652a684efb2ccc0af11a78984c7d0',
    SITE / 'lmcache/cuda_ops.cpython-312-x86_64-linux-gnu.so':
        '6c8c6def903c50af60e94b74d57a8edd17eca028af1c8332348bc5c09b95bdde',
}


@functools.cache
def legacy():
    for path, expected in SOURCE_PINS.items():
        assert hashlib.sha256(path.read_bytes()).hexdigest() == expected, path
    spec = importlib.util.spec_from_file_location('_glm51_v11_run', RUNNER)
    module = importlib.util.module_from_spec(spec)
    saved_path = sys.path[:]
    try:
        spec.loader.exec_module(module)
    finally:
        sys.path[:] = saved_path
    module.V11 = BACKEND.parent
    module.LMCACHE_SITE_055 = str(SITE)
    module.LMCACHE_SITE = str(DEPS)
    module.LMCACHE_PYTHONPATH = f'{SITE}:{DEPS}'
    module.LMCACHE_HMA = True
    module.LMCACHE_CONNECTOR_MODULE = CONNECTOR
    return module


def lmcache_command(root, gpus, config, runtime, *, pool_gib=L1_GIB):
    output = root / 'lmcache'
    command = [
        'docker', 'create', '--network', 'host', '--ipc', 'host',
        '--pull', 'never', '--gpus', '"device=' + ','.join(gpus) + '"',
        '--cpus', '8', '--memory', f'{max(128, pool_gib + 64)}g', '--pids-limit', '4096',
        '--ulimit', 'memlock=-1:-1', '--user', '2147:2147', '--stop-signal', 'SIGTERM',
        '--label', 'sllm.v4.guard=shared-store-validation', '--name', root.name + '-lmcache',
        '--tmpfs', '/tmp:rw,exec,nosuid,size=4g,mode=1777', '--entrypoint', config['python'],
        '--mount', f'type=bind,src={runtime},dst=/usr/local/lib/python3.12/dist-packages,readonly',
        '--mount', f'type=bind,src={output},dst=/output',
        '--mount', 'type=bind,src=/etc/passwd,dst=/etc/passwd,readonly',
    ]
    env = dict(HOME='/output', PYTHONDONTWRITEBYTECODE='1', HUMMING_DISABLE_PARALLEL_BUILD='1',
               NUMBA_CACHE_DIR='/tmp/numba-cache',
               CUDA_VISIBLE_DEVICES='0,1,2,3,4,5,6,7',
               LD_LIBRARY_PATH='/usr/local/nvidia/lib:/usr/local/nvidia/lib64:'
                               '/usr/local/lib/python3.12/dist-packages/torch/lib:/usr/local/cuda/lib64')
    for key, value in env.items():
        command.extend(('-e', f'{key}={value}'))
    command.extend((config['image_id'], '-Bu', '-m', 'lmcache.v1.multiprocess.http_server',
                    '--host', '127.0.0.1', '--port', str(MQ_PORT), '--transport', 'zmq',
                    '--http-host', '127.0.0.1', '--http-port', str(HTTP_PORT), '--chunk-size', '256',
                    '--l1-size-gb', str(pool_gib), '--l1-init-size-gb', str(pool_gib),
                    '--eviction-policy', 'LRU', '--supported-transfer-mode', 'lmcache_driven'))
    return command


def create_lmcache(root, gpus, config, runtime, *, pool_gib=L1_GIB):
    output = root / 'lmcache'
    output.mkdir(exist_ok=True)
    command = lmcache_command(root, gpus, config, runtime, pool_gib=pool_gib)
    write(output / 'launch.json', dict(command=command, image=config['image_id'],
                                      torch=config['torch'], lmcache='0.5.5',
                                      source_pins={str(path): sha for path, sha in SOURCE_PINS.items()}))
    return call(*command, timeout=120)


def legacy_input(path, native_target=None, utilization=None):
    document = json.loads(path.read_bytes())
    document['capture_before_shutdown'] = True
    document['config'].update(
        enable_prefix_caching=False,
        disable_hybrid_kv_cache_manager=False,
        v11_kv_transfer_config=dict(
            kv_connector='LMCacheMPConnector', kv_connector_module_path=CONNECTOR,
            kv_role='kv_both', kv_connector_extra_config={
                'lmcache.mp.host': 'tcp://127.0.0.1', 'lmcache.mp.port': MQ_PORT,
            }),
    )
    if utilization is not None:
        document['config']['gpu_memory_utilization'] = utilization
    if native_target is not None:
        document['scenario'] = 'native'
        document['config'].update(load_format='safetensors', pretrained_model_name_or_path=native_target)
        document['config'].pop('model_loader_extra_config', None)
    seed = next(item['payload']['input_tokens'] for item in document['requests']
                if item['payload'].get('input_tokens'))
    tokens = (seed * ((512 + len(seed) - 1) // len(seed)))[:512]
    document['requests'].append(dict(
        name='kv_fill', purpose='V11 Host KV fill request',
        payload=dict(input_tokens=tokens, temperature=0, top_p=1.0, top_k=0, min_p=0.0,
                     seed=20261024, n=1, max_tokens=8, ignore_eos=True, logprobs=0),
        expected=dict(content='', token_ids=[], finish_reason='length',
                      prompt_tokens=512, completion_tokens=8), length_only=True))
    return document


def wait_marker(path, process, deadline):
    while not path.exists():
        if process.poll() is not None:
            raise RuntimeError(f'Backend exited {process.returncode} before {path.name}')
        if time.monotonic_ns() >= deadline:
            raise TimeoutError(str(path))
        time.sleep(.2)


def run_glm51(root, deadline, gpus, on_filled):
    return run_legacy_backend(root, deadline, gpus, on_filled, key='G')


def run_legacy_backend(root, deadline, gpus, on_filled, *, key, native_target=None,
                       utilization=None, before_activate=None):
    v11 = legacy()
    root.mkdir(exist_ok=True)
    (root / 'events').mkdir()
    name = v11.MODEL_INPUT[key]
    document = legacy_input(INPUT.with_name(name + '-input.json'), native_target, utilization)
    write(root / f'{name}-input.json', document)
    cid, command = v11.backend_container(root.parent, root, key, gpus,
                                         input_path=root / f'{name}-input.json', with_lmcache=True)
    guard = log = process = None
    try:
        info = v11.row(cid)
        assert info['Image'] == v11.profiles[name]['image']
        assert info['HostConfig']['DeviceRequests'][0]['DeviceIDs'] == gpus
        write(root / 'container-created.json', dict(id=cid, command=command, inspect=info))
        guard, log = v11.start_guard(cid, root, deadline, 'backend')
        with (root / 'backend.log').open('x') as backend_log:
            process = subprocess.Popen(['docker', 'start', '--attach', cid],
                                       stdout=backend_log, stderr=subprocess.STDOUT)
            wait_marker(root / 'waiting.json', process, min(deadline, time.monotonic_ns() + 60 * 10**9))
            if before_activate is not None:
                before_activate()
            activation = time.monotonic_ns()
            (root / 'start-model').touch(exist_ok=False)
            wait_marker(root / 'awaiting-shutdown-sample.json', process, deadline)
            checks = {item['name']: json.loads((root / f"before-{item['name']}-checks.json").read_bytes())
                      for item in document['requests']}
            assert all(check['passed'] for check in checks.values()), checks
            live = on_filled(root)
            (root / 'shutdown-sampled').touch(exist_ok=False)
            assert process.wait(timeout=max(1, min(120, (deadline-time.monotonic_ns())/1e9))) == 0
        assert guard.wait(timeout=25) == 0
        qualification = json.loads((root / 'backend-passed.json').read_bytes())
        assert qualification['correctness'] and qualification['normal_shutdown']
        names = ['business_arithmetic'] if key == 'G' else [
            item['name'] for item in document['requests'] if item['name'] != 'kv_fill']
        responses = [json.loads((root / f'before-{name}-response.json').read_bytes())['received_ns']
                     for name in names]
        response_ns = min(responses)
        assert response_ns > activation
        ranks = v11.rank_coverage(root)['ranks']
        if native_target is None:
            assert ranks == list(range(8)), ranks
        return dict(passed=True, gold=True, backend_exit=0, ranks=ranks, activation_ns=activation,
                    response_ns=response_ns, seconds=(response_ns-activation)/1e9, live=live)
    finally:
        if log is not None:
            log.close()
        if v11.row(cid)['State']['Running']:
            (root / 'shutdown-sampled').touch()
            if process is not None:
                try:
                    process.wait(timeout=30)
                except subprocess.TimeoutExpired:
                    pass
        if v11.row(cid)['State']['Running']:
            call('docker', 'stop', '--time', '120', cid, timeout=150)
        state = v11.row(cid)['State']
        write(root / 'container-exit.json', state)
        if guard is not None:
            if state['Status'] == 'created' and guard.poll() is None:
                guard.terminate()
            guard.wait(timeout=25)
        call('docker', 'rm', cid)
