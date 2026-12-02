"""Build v6 CPU plans from the single-node launch receipts."""
from argparse import ArgumentParser
from hashlib import sha256
import importlib.util
import json
import re
from pathlib import Path
import socket

BASE = Path(__file__).resolve().parent
MATRIX = BASE / 'configs/formal-matrix.json'
NODES = {'@@P_HOST@@': 'P', '@@P_HOST@@': 'P', '@@D_HOST@@': 'D', '@@D_HOST@@': 'D'}
IP = {'P': '@@P_ADDRESS@@', 'D': '@@D_ADDRESS@@'}
LOCAL = {role: Path(f'@@VOLUME_PREFIX@@{brick}@@VOLUME_SUFFIX@@/pd-1p1d-baselines') for role, brick in [('P', 2), ('D', 1)]}
SITE = '/opt/sllm-v4/lib/python3.12/site-packages'
NIXL = 'distributed/kv_transfer/kv_connector/v1/nixl'
COMMON = Path('@@PROJECTS_ROOT@@/sllm-v4-pro/cache-competition-20261109')
SHIM = COMMON / 'glm53-sleep-lmcache-20261119/glm53_cumem_posix.so'
MODEL_INDEX = {'K': 0, 'G': 1, 'D': 2}
RUN = r'PD-V6-(?:B1|B2)-[A-Z0-9-]+-\d{8}T\d{6}Z'


def read(path):
    return json.loads(path.read_text())


def digest(path):
    return sha256(path.read_bytes()).hexdigest()


def module(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    loader = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(loader)
    return loader


def bind(source, target):
    return dict(source=str(source), target=target)


def check_tree(root, name, expected):
    manifest = root / name
    if digest(manifest) != expected:
        raise ValueError(f'manifest drift: {manifest}')
    for line in manifest.read_text().splitlines():
        checksum, relative = line.split(maxsplit=1)
        if digest(root / relative) != checksum:
            raise ValueError(f'overlay drift: {root / relative}')


def checkpoint_info(root, expected):
    for name, checksum in expected.items():
        if digest(root / name) != checksum:
            raise ValueError(f'checkpoint metadata drift: {root / name}')
    index = read(root / 'model.safetensors.index.json')
    names = sorted(set(index['weight_map'].values()))
    sizes = [(n, (root / n).stat().st_size) for n in names]
    if not sizes or not all(size > 0 for _, size in sizes):
        raise ValueError(f'empty checkpoint shard: {root}')
    return dict(metadata_sha256=expected, shard_count=len(sizes), shard_bytes=sum(s for _, s in sizes),
                relative_shard_sizes_sha256=sha256(json.dumps(sizes).encode()).hexdigest())


def transport(engine_id, role, model):
    return dict(kv_connector='NixlConnector',
                kv_role={'P': 'kv_producer', 'D': 'kv_consumer'}[role] if model == 'G' else 'kv_both',
                kv_buffer_device='cuda', kv_load_failure_policy='fail', engine_id=engine_id)


def pd20_prefill_drain():
    # Kimi 与 V4 共用冻结 0.20.1 Scheduler 的 NIXL 完成态空步。
    source = BASE / 'phase1c-overlay/kimi_prefill_scheduler.py'
    if digest(source) != '08147080f4503a878c9156a97d9baa85f64c007f69166700411748b5e267bca0':
        raise ValueError('vLLM 0.20.1 Prefill NIXL drain scheduler drift')
    return bind(source, f'{SITE}/vllm/v1/core/sched/scheduler.py')


def kimi_overlay(role, engine_id):
    suffix = {'P': 'bC7fTtip', 'D': 'NXi0byu2'}[role]
    root = LOCAL[role] / f'cache/phase1c-integrated.{suffix}'
    check_tree(root, 'source-sha256.txt', '2b48a59a99fb4d3f81a3aefa3f34821bff910a39ab5ca83d5db1966ee605384b')
    files = read(root / 'manifest.json')['files']
    ro = [bind(root / name, item['image_path']) for name, item in files.items()]
    ro += [bind(root / path, f'{SITE}/vllm/{path}') for path in
           ('v1/engine/core.py', 'entrypoints/openai/api_server.py')]
    ro += [bind(root / f'nixl/{name}.py', f'{SITE}/vllm/{NIXL}/{name}.py')
           for name in ('metadata', 'scheduler', 'worker')]
    ro += [bind(root / 'support', '/pd-support'), bind(root / 'cumem.py', f'{SITE}/vllm/device_allocator/cumem.py')]
    cfg = transport(engine_id, role, 'K')
    paths = ['/pd-support']
    ext = 'pd_nixl_worker.PDKimiNixlRebindWorkerExtension'
    if role == 'P':
        cfg = read(BASE / 'configs/phase1c-p-transfer.json') | {'engine_id': engine_id}
        v4 = module('v4_pd_mounts', BASE / 'phase2b-v4-hma/worker_mounts.py')
        prefill = v4.STAGES[role] / 'prefill'
        v4.pinned_files(prefill, v4.PREFILL_SHA)
        # 两个子连接器均支持 HMA，保持单机 Kimi 的显式配置。
        ro += [bind(prefill / 'multi_connector.py', f'{SITE}/vllm/{Path(NIXL).parent}/multi_connector.py'),
               bind(root / 'v7_sleep_worker.py', f'{SITE}/sllm_store/v7_sleep_worker.py')]
        ro.append(pd20_prefill_drain())
        ext = 'pd_kimi_p_worker.PDKimiPrefillWorkerExtension'
    environment = {'PD_1C_CONTROL_SOCKET': '/pd-run/control/engine.sock'}
    if role == 'P':
        environment['V11_B2_LMCACHE_FD_SOCKET'] = '/joint-ipc/kv.sock'
    return dict(mounts_ro=ro, kv_transfer_config=cfg, python_path_entries=paths,
                environment=environment, worker_extension_cls=ext)


def glm_overlay(role, engine_id):
    cfg = transport(engine_id, role, 'G')
    if role == 'P':
        cfg = cfg | dict(kv_connector='MultiConnector', kv_role='kv_both',
                         kv_connector_extra_config=dict(connectors=[
                             cfg.copy(),
                             dict(kv_connector='SleepLMCacheConnector', kv_role='kv_both',
                                  kv_connector_module_path='glm53_sleep_connector',
                                  kv_connector_extra_config={
                                      'lmcache.mp.server_urls': ['tcp://127.0.0.1:18555'],
                                      'lmcache.mp.mp_transfer_mode': 'lmcache_driven',
                                      'lmcache.mp.use_vmm_api': True})]))
    source = BASE / 'phase2a-glm53/worker_mounts.py'
    if source.is_file():
        return module('glm53_pd_mounts', source).plan(role, engine_id)
    return dict(mounts_ro=[], kv_transfer_config=cfg, python_path_entries=[], environment={},
                worker_extension_cls=None, pending=['GLM-5.3 native 0.30.0 PD Sleep/epoch overlay'])


def worker(matrix, role, model, name):
    spec = matrix['runtime'][model]
    config = dict(spec['engine'])
    model_path = Path(spec['checkpoints'][role])
    evidence = checkpoint_info(model_path, spec['checkpoint_metadata_sha256'])
    pending = []
    if model == 'K':
        overlay = kimi_overlay(role, name)
    elif model == 'D':
        v4 = module('v4_pd_mounts', BASE / 'phase2b-v4-hma/worker_mounts.py')
        overlay = v4.plan(role, name)
        overlay['worker_extension_cls'] = overlay['engine_argv'][-1]
        if role == 'D':
            overlay['mounts_ro'].append(bind(COMMON / 'v11-b2-l1-kdk-exact-20261118/cumem.py',
                                              f'{SITE}/vllm/device_allocator/cumem.py'))
        else:
            overlay['mounts_ro'].append(pd20_prefill_drain())
    else:
        overlay = glm_overlay(role, name)
        pending.extend(overlay.get('pending', []))
    ro = list(overlay['mounts_ro'])
    paths = list(overlay['python_path_entries'])
    timing_sources = ('pd_cold_timing.py', 'pd_cold_worker.py')
    ro.extend(bind(BASE / n, f'/v6-timing/{n}') for n in timing_sources)
    paths.append('/v6-timing')
    config['worker_cls'] = 'pd_cold_worker.TimedWorker'
    ro.extend([bind(model_path, config['model']), bind('/etc/passwd', '/etc/passwd'), bind('/etc/group','/etc/group')])
    if model in {'K', 'D'}:
        deps = {'P': 'nixl-0.10.1.hCU0AhaZ', 'D': 'nixl-0.10.1.GAwzR4iK'}[role]
        ro.append(bind(LOCAL[role] / 'cache' / deps, '/pd-deps'))
        paths.append('/pd-deps/site')
        if role == 'P':
            for src, dst in [('lmcache055-v11hma-site', '/pd-lmc055'), ('lmcache-site', '/pd-lmcdeps')]:
                ro.append(bind(Path('@@VOLUME_1@@/boyjiang') / src, dst))
                paths.append(dst)
    shim_target = '/control-cumem.so' if model == 'G' else '/joint-cumem.so'
    if shim_target not in {m['target'] for m in ro}:
        ro.append(bind(SHIM, shim_target))
    if digest(SHIM) != '9a75e7328234dde93c63fc180c8cfd62cf58b62d172a4e3c9923d58ccd385b3b':
        raise ValueError('CuMem shim drift')
    i = MODEL_INDEX[model]
    env = dict(spec['environment']) | dict(overlay['environment']) | dict(
        PYTHONPATH=':'.join(paths), HOME='/output', USER='boyjiang', LOGNAME='boyjiang',
        PYTHONDONTWRITEBYTECODE='1', VLLM_PLUGINS='', LD_PRELOAD=shim_target,
        VLLM_HOST_IP=IP[role], VLLM_NIXL_SIDE_CHANNEL_HOST=IP[role],
        VLLM_NIXL_SIDE_CHANNEL_PORT=str(25600+16*i), VLLM_DISABLE_REQUEST_ID_RANDOMIZATION='1',
        VLLM_LOGGING_LEVEL='DEBUG', UCX_IB_GID_INDEX='3', UCX_IB_ROCE_REACHABILITY_MODE='route',
        UCX_NET_DEVICES='mlx5_1:1', UCX_TLS='rc,self,cuda_copy,cuda_ipc', UCX_MAX_RNDV_RAILS='1',
        UCX_RCACHE_MAX_UNRELEASED='1024', UCX_LOG_LEVEL='info',
        HF_HOME='/output/cache/hf', TORCHINDUCTOR_CACHE_DIR='/output/cache/inductor',
        TRITON_CACHE_DIR='/output/cache/triton', CUDA_CACHE_PATH='/output/cache/cuda',
        VLLM_CACHE_ROOT='/output/cache/vllm')
    if model == 'G' and env.get('PD_GLM53_UCX_FOUR_RAILS') == '1':
        for key in ('UCX_TLS', 'UCX_RCACHE_MAX_UNRELEASED'):
            env[key] = overlay['environment'][key]
        env.pop('UCX_CUDA_COPY_DMABUF', None)
    if role == 'D':
        env.pop('LMCACHE_MP_TRANSFER_MODE', None)
    config.pop('trace_debug', None)
    config.pop('v11_kv_transfer_config', None)
    config['kv_transfer_config'] = overlay['kv_transfer_config']
    config['worker_extension_cls'] = overlay['worker_extension_cls']
    config.update(host=IP[role], port=(25100 if role == 'P' else 25200)+i,
                  served_model_name=[config['model']], enable_request_id_headers=True)
    for item in ro:
        if not Path(item['source']).exists():
            raise FileNotFoundError(item['source'])
    if len({m['target'] for m in ro}) != len(ro):
        raise ValueError('duplicate bind mount target')
    return dict(role=role, model=model, image_id=spec['image_id'], python=spec['python'],
                docker=dict(user=spec['user'], cpus=spec['cpus'], memory=spec['memory'], ipc=spec['ipc'],
                            network='host', memlock=spec['ulimit'], log_driver='json-file',
                            log_options={'max-size':'100m','max-file':'3'}),
                mounts_ro=ro, environment=env, engine=config, checkpoint=str(model_path),
                checkpoint_identity=evidence, runtime_dirs=['output','control']+(['lmcache-fd'] if role == 'P' else []),
                checkpoint_revision=spec['revision'], cold_timing_sha256={n:digest(BASE/n) for n in timing_sources}, blockers=pending)


def sequence_steps(matrix, sequence, baseline, closure_model, *, store_closure=False):
    if store_closure:
        from v7_phase_a import B1_CLOSURE_MODELS
        codes = B1_CLOSURE_MODELS
    else:
        codes = [closure_model,closure_model] if closure_model else matrix['sequences'][sequence]
    seen = set()
    steps = []
    for i, code in enumerate(codes):
        if baseline == 'B1':
            action = 'start_store_new_worker' if i or closure_model or store_closure else 'load_safetensors_cold'
        else:
            action = 'wake_checkpoint_same_worker' if code in seen else 'load_safetensors_cold'
        steps.append(dict(step=i, model=code, old_model=codes[i-1] if i else None,
                          action=action, measurement='switch' if i else (
                              'first_store_start' if action=='start_store_new_worker' else 'first_cold_start')))
        seen.add(code)
    return steps


def make_plan(matrix, sequence, role, run_id=None, baseline='B2', closure_model=None,
              *, config_lock=None, config_lock_sha256=None, b2_receipts=None):
    assert matrix['protocol'] == 'v6' and matrix['host_kv']['prefill_gib'] == 813
    if baseline not in ('B1','B2') or (closure_model is not None and closure_model not in MODEL_INDEX):
        raise ValueError('invalid baseline or model')
    if run_id is not None and (not re.fullmatch(RUN, run_id) or run_id.split('-')[2] != baseline):
        raise ValueError('invalid v6 run ID')
    formal_b2 = bool(run_id and run_id.startswith('PD-V6-B2-V7B-'))
    planned_b1 = bool(run_id and run_id.startswith('PD-V6-B1-V7C-'))
    direct_s1 = bool(run_id and re.fullmatch(r'PD-V6-(?:B2-V7B|B1-V7C)-S[123]-\d{8}T\d{6}Z', run_id)
                     and config_lock is None and config_lock_sha256 is None and b2_receipts is None)
    if not direct_s1 and (bool(config_lock) != (formal_b2 or planned_b1)
                          or bool(config_lock_sha256) != (formal_b2 or planned_b1)
                          or bool(b2_receipts) != planned_b1):
        raise ValueError('V7B/V7C plans require the configuration lock; V7C also needs B2 receipts')
    ident = run_id or f'v6-cpu-plan-{sequence}'
    steps = sequence_steps(matrix, sequence, baseline, closure_model,
                           store_closure=planned_b1 and run_id.startswith('PD-V6-B1-V7C-CLOSURE-'))
    seen = {row['model'] for row in steps}
    workers = {code: worker(matrix, role, code, f'{ident}-{role}-{code}') for code in sorted(seen)}
    # 固定 GSM8K 保留 4096 个输出 token，只扩展 B1 GLM 闭环。
    if run_id and re.fullmatch(r'PD-V6-B1-G-GSM4096-\d{8}T\d{6}Z', run_id):
        if closure_model != 'G' or sequence != 'S1':
            raise ValueError('GSM4096 requires the dedicated GLM B1 closure')
        workers['G']['engine']['max_model_len'] = 4608
    result = dict(protocol='v6', baseline=baseline, run_id=run_id, sequence=sequence,
                  closure_model=closure_model, role=role, matrix_sha256=digest(MATRIX),
                  host_kv_gib=813 if role == 'P' else 0, weight_store_gib=0,
                  workers=workers, steps=steps, end_release_s=60)
    if baseline == 'B1':
        store = module('pd_store_plan', BASE / 'b1-v6/store_plan.py')
        check_tree(BASE/'b1-v6','SHA256SUMS','bd75ce59e39db7bce72aa4ac0d15106f76628cf9b5f2a8ef4abc039311f22f7d')
        result['weight_store_gib'] = 864
        if planned_b1:
            from v7_kimi_store_copy import TARGET, verify_receipt
            if role == 'D':
                result['v7_kimi_store_copy'] = verify_receipt()
            store.ARTIFACTS['K']['D'] = str(TARGET)
            result['v7_b1_store_paths'] = store.ARTIFACTS
        result['store_sidecar'] = store.sidecar(role)
        result['store_workers'] = {}
        for code, spec in workers.items():
            overrides = store.worker_overrides(role, code, spec)
            result['store_workers'][code] = spec | overrides | dict(
                environment=spec['environment'] | overrides['environment'],
                engine=spec['engine'] | overrides['engine'],
                mounts_ro=[m for m in spec['mounts_ro'] if m['target'] not in {
                    o['target'] for o in overrides['mounts_ro'] if o['target']==f'{SITE}/sllm_store/v4_source_pins.json'
                }] + overrides['mounts_ro'],
                blockers=spec['blockers'] + overrides['blockers'])
    if run_id and run_id.startswith('PD-V6-B2-V7A-'):
        from v7_phase_a import bind_cache_probe
        source = (BASE / 'v7-stage-a/source-manifest.sha256').read_text().strip()
        return bind_cache_probe(result, BASE / 'v7-stage-a', source)
    if formal_b2:
        from v7_phase_a import bind_b2_config
        return bind_b2_config(result, config_lock, config_lock_sha256)
    if planned_b1:
        from v7_phase_a import bind_b1_config
        return bind_b1_config(result, config_lock, config_lock_sha256, b2_receipts)
    return result


def main():
    parser = ArgumentParser(description=__doc__)
    parser.add_argument('sequence', choices=('S1', 'S2', 'S3'))
    parser.add_argument('--run-id')
    parser.add_argument('--baseline', choices=('B1','B2'), default='B2')
    parser.add_argument('--closure-model', choices=MODEL_INDEX)
    parser.add_argument('--config-lock', type=Path)
    parser.add_argument('--config-lock-sha256')
    parser.add_argument('--b2-receipts', type=Path, help='Phase B receipt index for V7C')
    parser.add_argument('--write', type=Path)
    args = parser.parse_args()
    role = NODES[socket.gethostname().split('.')[0]]
    value = make_plan(read(MATRIX), args.sequence, role, args.run_id, args.baseline, args.closure_model,
                      config_lock=args.config_lock, config_lock_sha256=args.config_lock_sha256,
                      b2_receipts=args.b2_receipts)
    output = json.dumps(value, indent=2) + '\n'
    if args.write:
        args.write.write_text(output)
    else:
        print(output, end='')


if __name__ == '__main__':
    main()
