"""Role-specific mount plan for the exact GLM-5.3 vLLM 0.30.0 image."""
from hashlib import sha256
from pathlib import Path

HERE = Path(__file__).resolve().parent
STAGE = HERE/'glm53-v6.dmabuf-mr1g.20261123'
MANIFEST = 'bcfdacec1c14918ac2f3837a8edc6d2633d91875973062f6d6a922b7635b60be'
SITE = Path('/usr/local/lib/python3.12/dist-packages')
P_RUNTIME = Path('@@VOLUME_0@@@@ACCOUNT_SUFFIX@@/glm53-store-bridge.ZY0JHwah/runtime-dist-packages')
D_RUNTIME = Path('@@VOLUME_1@@@@ACCOUNT_SUFFIX@@/pd-1p1d-baselines/cache/glm53-runtime-dist-packages')
HISTORY = Path('@@PROJECTS_ROOT@@/sllm-v4-pro/cache-competition-20261109/glm53-four-condition-20261118')


def plan(role, engine_id):
    manifest = (STAGE/'SHA256SUMS').read_bytes()
    if sha256(manifest).hexdigest() != MANIFEST:
        raise ValueError('GLM-5.3 patch manifest changed')
    ro = []
    for line in manifest.decode().splitlines():
        digest, relative = line.split(maxsplit=1)
        source = STAGE/relative
        if sha256(source.read_bytes()).hexdigest() != digest:
            raise ValueError(f'GLM-5.3 overlay changed: {relative}')
        if relative.startswith('vllm/'):
            ro.append(dict(source=str(source),target=str(SITE/relative)))
    runtime = P_RUNTIME if role == 'P' else D_RUNTIME
    missing = []
    if not runtime.is_dir():
        missing.append(f'GLM-5.3 frozen runtime is missing at {runtime}')
    else:
        ro.insert(0,dict(source=str(runtime),target=str(SITE)))
    base_loader = HISTORY/'base_loader.py'
    if sha256(base_loader.read_bytes()).hexdigest() != '2a987c8e28f6701fe26ec29d8f657a373a7e1511737b7fec88739c4e20486353':
        raise ValueError('GLM-5.3 native loader source changed')
    ro += [dict(source=str(base_loader),target=str(SITE/'vllm/model_executor/model_loader/base_loader.py')),
           dict(source=str(STAGE/'support'),target='/pd-glm')]
    env = dict(PD_1C_CONTROL_SOCKET='/pd-run/control/engine.sock',
               PD_GLM53_UCX_FOUR_RAILS='1', UCX_RCACHE_MAX_UNRELEASED='0',
               UCX_MEMTYPE_REG_WHOLE_ALLOC_TYPES='',
               UCX_IB_GPU_DIRECT_RDMA='yes', UCX_IB_REG_MT_THRESH='inf',
               UCX_IB_REG_RETRY_CNT='3',
               UCX_TLS='rc_mlx5,ud_mlx5:aux,self,cuda_copy,cuda_ipc')
    # TP8 集合通信留在节点内，跨节点 KV 仍由 NIXL 的 UCX 四轨传输。
    env['NCCL_IB_DISABLE'] = '1'
    ext = 'pd_glm53_rebind.PDGLM53NixlWorkerExtension'
    nixl = dict(kv_connector='NixlConnector',kv_role='kv_producer' if role == 'P' else 'kv_consumer',
                kv_buffer_device='cuda',kv_load_failure_policy='fail',engine_id=engine_id,
                kv_connector_extra_config={'num_threads':1})
    cfg = nixl
    if role == 'D':
        env['PD_GLM53_READ_AUDIT'] = '1'
    if role == 'P':
        ext = 'pd_glm53_worker.PDGLM53PrefillWorkerExtension'
        env['V11_B2_LMCACHE_FD_SOCKET'] = '/joint-ipc/kv.sock'
        env['GLM53_SLEEP_FD_SOCKET'] = env['V11_B2_LMCACHE_FD_SOCKET']
        env['LMCACHE_MP_TRANSFER_MODE'] = 'lmcache_driven'
        local = dict(kv_connector='SleepLMCacheConnector',kv_role='kv_both',
                     kv_connector_module_path='glm53_sleep_connector',kv_connector_extra_config={
                         'lmcache.mp.server_urls':['tcp://127.0.0.1:18555'],
                         'lmcache.mp.use_vmm_api':True,
                         'lmcache.mp.mp_transfer_mode':'lmcache_driven'})
        nixl_child = {key:value for key,value in nixl.items() if key != 'engine_id'}
        cfg = nixl | dict(kv_connector='MultiConnector', kv_role='kv_both',
                          kv_connector_extra_config={'connectors':[nixl_child,local]})
    return dict(mounts_ro=ro,environment=env,python_path_entries=['/pd-glm'],
                worker_extension_cls=ext,kv_transfer_config=cfg,pending=missing)
