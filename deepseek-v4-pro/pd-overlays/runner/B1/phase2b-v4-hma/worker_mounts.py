"""Emit the role-specific V4 Sleep adapter mounts and connector options."""
import argparse
import hashlib
import json
from pathlib import Path
import socket

SITE = Path('/opt/sllm-v4/lib/python3.12/site-packages')
STAGES = {
    'P': Path('@@VOLUME_2@@@@ACCOUNT_SUFFIX@@/pd-1p1d-baselines/cache/phase2-v4-sleep-pd.aoiFnR9N'),
    'D': Path('@@VOLUME_1@@@@ACCOUNT_SUFFIX@@/pd-1p1d-baselines/cache/phase2-v4-sleep-pd.iQGiz0v2'),
}
NODES = {'@@P_HOST@@': 'P', '@@P_HOST@@': 'P', '@@D_HOST@@': 'D', '@@D_HOST@@': 'D'}
COMMON_SHA = 'c6bd3ee7fbdf0b48046f937db660bc016081f30f4d22780752d1f9ad50f473b5'
PREFILL_SHA = 'bcd216453152b2fc424bc557db5df96ab3b476785164db5654a921d313367c6b'


def pinned_files(root, expected):
    manifest = (root / 'SHA256SUMS').read_bytes()
    if hashlib.sha256(manifest).hexdigest() != expected:
        raise ValueError(f'V4 adapter manifest changed: {root}')
    for row in manifest.decode().splitlines():
        checksum, relative = row.split('  ', 1)
        if hashlib.sha256((root / relative).read_bytes()).hexdigest() != checksum:
            raise ValueError(f'V4 adapter content changed: {root / relative}')


def plan(role, engine_id):
    staging = STAGES[role]
    common = staging / 'common' if role == 'P' else staging
    pinned_files(common, COMMON_SHA)
    root = SITE / 'vllm'
    nixl = root / 'distributed/kv_transfer/kv_connector/v1/nixl'
    mounts = [(str(common), '/pd-v4-common')]
    mounts += [(str(common / name), str(root / name)) for name in ('v1/engine/core.py', 'entrypoints/openai/api_server.py')]
    mounts += [(str(common / 'nixl' / name), str(nixl / name)) for name in ('metadata.py', 'scheduler.py')]
    mounts.append((str(Path(__file__).resolve().parents[1] / 'v4-nixl-rank-worker.py'), str(nixl / 'worker.py')))
    mounts += [
        (str(common / 'layerwise.py'), str(root / 'model_executor/model_loader/reload/layerwise.py')),
        (str(common / 'meta.py'), str(root / 'model_executor/model_loader/reload/meta.py')),
        (str(common / 'deepseek_v4.py'), str(root / 'model_executor/models/deepseek_v4.py')),
        (str(common / 'v4_source_pins.json'), str(SITE / 'sllm_store/v4_source_pins.json')),
    ]

    transport = dict(kv_connector='NixlConnector', kv_role='kv_both',
                     kv_buffer_device='cuda', kv_load_failure_policy='fail',
                     kv_connector_extra_config={'num_threads':1})
    env = {'SLLM_V11_V4_MARLIN_REBIND': '1',
           'PD_1C_CONTROL_SOCKET': '/pd-run/control/engine.sock'}
    paths = ['/pd-v4-common']
    ext = 'pd_nixl_worker.PDV4DecodeWorkerExtension'
    if role == 'P':
        prefill = staging / 'prefill'
        pinned_files(prefill, PREFILL_SHA)
        mounts += [
            (str(prefill), '/pd-v4-prefill'),
            (str(prefill / 'v7_sleep_worker.py'), str(SITE / 'sllm_store/v7_sleep_worker.py')),
            (str(prefill / 'cumem.py'), str(root / 'device_allocator/cumem.py')),
            (str(prefill / 'multi_connector.py'), str(nixl.parent / 'multi_connector.py')),
            (str(prefill / 'glm53_cumem_posix.so'), '/joint-cumem.so'),
        ]
        env.update(V4_SLEEP_FD_SOCKET='/joint-ipc/kv.sock', LD_PRELOAD='/joint-cumem.so',
                   LMCACHE_MP_TRANSFER_MODE='lmcache_driven')
        paths.insert(0, '/pd-v4-prefill')
        ext = 'pd_v4_worker.PDV4PrefillWorkerExtension'
        local = dict(kv_connector='LMCacheMPConnector', kv_role='kv_both',
                     kv_connector_module_path='v4_sleep_worker',
                     kv_connector_extra_config={
                         'lmcache.mp.server_urls': ['tcp://127.0.0.1:18555'],
                         'lmcache.mp.mp_transfer_mode': 'lmcache_driven',
                         'lmcache.mp.use_vmm_api': True,
                         'lmcache.mp.isolated_ipc': False})
        transport = dict(transport, kv_connector='MultiConnector',
                         kv_connector_extra_config={'connectors': [transport, local]})
    transport['engine_id'] = engine_id
    return dict(role=role, mounts_ro=[dict(source=s, target=t) for s,t in mounts],
                python_path_entries=paths, environment=env, kv_transfer_config=transport,
                engine_argv=['--enable-sleep-mode', '--no-disable-hybrid-kv-cache-manager',
                             '--tokenizer-mode', 'deepseek_v4', '--kv-cache-dtype', 'fp8',
                             '--attention-config', '{"use_fp4_indexer_cache":false}',
                             '--worker-extension-cls', ext])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('engine_id')
    args = parser.parse_args()
    role = NODES[socket.gethostname().split('.')[0]]
    print(json.dumps(plan(role, args.engine_id), indent=2))


if __name__ == '__main__':
    main()
