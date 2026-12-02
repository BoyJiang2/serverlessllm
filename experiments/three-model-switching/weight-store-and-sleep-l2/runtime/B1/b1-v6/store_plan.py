"""v6 B1 Store sidecar and exact in-place loader bindings."""
from hashlib import sha256
import json
from pathlib import Path

BASE = Path(__file__).resolve().parent
H = Path('@@PROJECTS_ROOT@@/sllm-v4-pro/cache-competition-20261109')
G = Path('@@VOLUME_0@@@@ACCOUNT_SUFFIX@@/glm53-store-bridge.ZY0JHwah')
SITE = '/opt/sllm-v4/lib/python3.12/site-packages'
ARTIFACTS = {
    'K': {'P': '@@VOLUME_1@@@@ACCOUNT_SUFFIX@@/kimi-k2.6/store-conversion-20261105-once/vllm/kimi-k2.6-sf-reference',
          'D': '@@VOLUME_1@@@@ACCOUNT_SUFFIX@@/kimi-new/store-conversion-20261105-once/vllm/kimi-k2.6-sf-reference'},
    'G': {'P': str(G/'glm53-store-export-20261118T121335Z'),
          'D': '@@VOLUME_2@@@@ACCOUNT_SUFFIX@@/pd-1p1d-baselines/glm53-store-export-20261118T121335Z'},
    'D': {'P': '@@VOLUME_3@@@@ACCOUNT_SUFFIX@@/sllm-three-model-store-20261109/v4/store-conversion-20261107T020633Z',
          'D': '@@VOLUME_3@@@@ACCOUNT_SUFFIX@@/pd-1p1d-baselines/v4-store-conversion-20261107T020633Z'},
}
FORMATS = {'K': 'sllm_kimi26_b2_postprocessed_inplace', 'G': 'sllm_glm53_b2_inplace',
           'D': 'sllm_v4_b2_inplace'}
DEADLINES = {'K': 'V11_B2_DEADLINE_NS', 'G': 'GLM53_DEADLINE_NS', 'D': 'V4_B2_STORE_DEADLINE_NS'}
COMPLETE = {'G': '91c01dcb07ee8b69e7ac393bcd1e0a639c051fd76ec64841255b654efb01175d',
            'D': '3333fe091f345128e72ce2763484ea33f95cbca0f820552027ce2c5af35c8e21'}
IMAGE = 'sha256:7d6a368950d1685904baf87e86a2aa7f367c381901cf4a475936d03f2674ad6d'
FINAL = H/'glm53-four-condition-20261118/formal-b1-runs/B1-GLM53-S1-20261120T232702Z'
BRIDGE_SHA = '8e48c21ae5c08ed40320a8c2edad2c65b48ab1288da57322be5cabeb22184043'
OBS = H/'cache-observer-build-v1/observed_checkpoint_store.so'


def digest(path):
    return sha256(path.read_bytes()).hexdigest()


def bind(source, target):
    return dict(source=str(source),target=str(target))


def artifact(role, code):
    root = Path(ARTIFACTS[code][role])
    logical = f'/data/pd-v6-store/{code}'
    if not root.is_dir():
        return root, logical, [f'missing {code} Store artifact at {root}']
    if code in COMPLETE and digest(root/'COMPLETE.json') != COMPLETE[code]:
        raise ValueError(f'{code} Store completion identity differs')
    if code == 'K' and {p.name for p in root.glob('rank_*')} != {f'rank_{i}' for i in range(8)}:
        raise ValueError('Kimi Store TP8 rank paths differ')
    return root, logical, []


def worker_overrides(role, code, worker):
    root, logical, blockers = artifact(role, code)
    engine = dict(load_format=FORMATS[code], model_loader_extra_config={'store':logical})
    if code == 'G':
        engine['model_loader_extra_config']['identity'] = json.loads((FINAL/'identity.json').read_text())
    if code == 'D':
        config = json.loads((FINAL/'02-D-v4/v4-input.json').read_text())['config']
        engine['model_loader_extra_config'] = dict(config['model_loader_extra_config'],store_path=logical)
    ro = [bind(BASE/'loader-overlay','/pd-store'),bind(BASE/'plugins','/pd-store-plugins')]
    if not blockers:
        ro.append(bind(root,logical))
    if code == 'G':
        bridge = BASE/'bridge'
        if digest(bridge/'sllm_store/_C.cpython-312-x86_64-linux-gnu.so') != BRIDGE_SHA:
            raise ValueError('GLM-5.3 Store bridge drift')
        ro.append(bind(bridge,'/pd-store-bridge'))
    else:
        old = BASE/f'{code}-loader-mounts.json'
        current = {m['target'] for m in worker['mounts_ro']}
        selected = [m for m in json.loads(old.read_text()) if m['target'] not in current]
        for m in selected:
            if digest(Path(m['source'])) != m['sha256']:
                raise ValueError(f'Store loader source drift: {m["source"]}')
        ro.extend(selected)
    if code in ('K', 'D'):
        # Keep the complete source gate, with the already authenticated PD engine core.
        target = f'{SITE}/sllm_store/v4_source_pins.json'
        core_target = f'{SITE}/vllm/v1/engine/core.py'
        core, = [Path(item['source']) for item in worker['mounts_ro'] if item['target'] == core_target]
        pins = BASE/f'{code}-pd-v4-source-pins.json'
        expected = json.loads(pins.read_text())['v1/engine/core.py']
        if digest(core) != expected:
            raise ValueError(f'{code} PD engine core differs from the pinned Store overlay')
        ro = [item for item in ro if item['target'] != target]
        # D already has a PD mount for the single-node V4 source pin; replace it in make_plan.
        ro.append(bind(pins, target))
    path = '/pd-store-plugins:/pd-store'
    if code == 'G':
        path += ':/pd-store-bridge'
    env = dict(VLLM_PLUGINS=f'pd_v6_{code.lower()}_store', STORAGE_PATH='/data',
               PYTHONPATH=path+':'+worker['environment']['PYTHONPATH'])
    if code == 'K' and worker['engine']['kv_transfer_config']['engine_id'].startswith(('PD-V6-B1-V7C-S1-', 'PD-V6-B1-V7C-S2-', 'PD-V6-B1-V7C-S3-')):
        env['KIMI_B1_TP_INIT_WATCHDOG'] = '1'
    if code == 'D':
        if worker['engine']['kv_transfer_config']['engine_id'].startswith(('PD-V6-B1-V7C-S1-', 'PD-V6-B1-V7C-S2-', 'PD-V6-B1-V7C-S3-')):
            env['V4_B1_DIRECT_S1_ROLE'] = role
            if role == 'P':
                env.update(NCCL_DEBUG='INFO', NCCL_DEBUG_SUBSYS='INIT,ENV,GRAPH,ALLOC,SHM,NET,P2P')
        env['V4_B2_STORE_EXTENSION_SHA256'] = 'bb74697fc2094b1691ab070ac9187fca3c666058587a3371cd96a1642ca01216'
    return dict(engine=engine,environment=env,mounts_ro=ro,blockers=blockers,
                store_artifact=dict(path=str(root),logical=logical,load_format=FORMATS[code]),
                deadline_env=DEADLINES[code])


def sidecar(role):
    mounts = [bind(H/'shared_store.py','/control/server.py'),bind('/etc/passwd','/etc/passwd'),
              bind(OBS,f'{SITE}/sllm_store/_checkpoint_store.cpython-312-x86_64-linux-gnu.so')]
    if digest(OBS) != '18bafcdbe2ee477172b0acd3cd77ad5cab840cbce99baac19d3f7dad24860c89':
        raise ValueError('Store observer drift')
    blocks=[]
    models={}
    for code in ARTIFACTS:
        path, logical, missing = artifact(role, code)
        blocks.extend(missing)
        models[code] = dict(source=str(path),container_path=logical)
        if not missing:
            mounts.append(bind(path,logical))
    return dict(role=role,image_id=IMAGE,python='/opt/sllm-v4/bin/python',
                engine_argv=['-B','/control/server.py','--root','/data','--pool',str(864<<30),'--chunk',str(32<<20)],
                docker=dict(network='host',pid='host',ipc='host',cpus=12,memory='1056g',memory_swap='1056g',
                            user='2147:2147',memlock='-1:-1',pids_limit=2048,stop_signal='SIGINT',
                            log_driver='json-file',log_options={'max-size':'100m','max-file':'3'}),
                mounts_ro=mounts,environment=dict(HOME='/tmp',LD_LIBRARY_PATH='/usr/local/nvidia/lib:'
                            '/usr/local/nvidia/lib64:/usr/local/cuda/lib64:'+SITE+'/sllm_store'),
                rpc={'host':'127.0.0.1','port':8073},artifacts=models,blockers=blocks)
