import glob, importlib, json
from pathlib import Path
from types import SimpleNamespace
import vllm.platforms as platforms
from vllm.platforms.cpu import CpuPlatform
# The pinned CUDA wheel cannot auto-detect a platform in a device-free container.
platforms._current_platform = CpuPlatform()
from vllm.config import KVTransferConfig
from vllm.distributed.kv_transfer.kv_connector.factory import KVConnectorFactory
from vllm.distributed.kv_transfer.kv_connector.v1.multi_connector import MultiConnector
from vllm.entrypoints.openai.cli_args import make_arg_parser, validate_parsed_serve_args
from vllm.engine.arg_utils import AsyncEngineArgs
from vllm.utils.argparse_utils import FlexibleArgumentParser
assert not glob.glob('/dev/nvidia*') and not Path('/dev/infiniband').exists()
p=Path('/pd-shared/configs/phase1c-p-transfer.json')
prefill=json.loads(p.read_bytes())
decode=dict(prefill['kv_connector_extra_config']['connectors'][0])
for role,transfer,ext in [
    ('P',prefill,'pd_kimi_p_worker.PDKimiPrefillWorkerExtension'),
    ('D',decode,'pd_nixl_worker.PDKimiNixlRebindWorkerExtension')]:
    transfer['engine_id']=f'1C-CPU-{role}'
    args=make_arg_parser(FlexibleArgumentParser()).parse_args([
        '--model','/mnt/raid/models/Kimi-K2.6','--tensor-parallel-size','8',
        '--pipeline-parallel-size','1','--max-model-len','32768',
        '--gpu-memory-utilization','0.72','--load-format','safetensors',
        '--enforce-eager','--distributed-executor-backend','mp',
        '--enable-sleep-mode','--disable-hybrid-kv-cache-manager',
        '--no-enable-prefix-caching','--worker-extension-cls',ext,
        '--kv-transfer-config',json.dumps(transfer)
    ])
    validate_parsed_serve_args(args)
    e=AsyncEngineArgs.from_cli_args(args)
    mod,_,cls=ext.rpartition('.')
    assert getattr(importlib.import_module(mod),cls)
    assert e.tensor_parallel_size==8 and e.pipeline_parallel_size==1 and e.enable_sleep_mode
    assert e.gpu_memory_utilization==0.72 and e.max_model_len==32768
    assert e.kv_cache_memory_bytes is None and e.kv_transfer_config.kv_load_failure_policy=='fail'
    connector=KVConnectorFactory.get_connector_class(e.kv_transfer_config)
    if role=='P':
        assert connector is MultiConnector
        children=connector._get_connector_classes_and_configs(SimpleNamespace(kv_transfer_config=e.kv_transfer_config))
        assert [x.__name__ for x,_ in children]==['NixlConnector','KimiSleepLMCacheConnector']
        assert all(cfg.kv_transfer_config.engine_id==transfer['engine_id'] for _,cfg in children)
        extra=children[1][1].kv_transfer_config.kv_connector_extra_config
        assert extra['lmcache.mp.use_vmm_api'] and extra['lmcache.mp.mp_transfer_mode']=='lmcache_driven'
    else:
        assert connector.__name__=='NixlConnector'
    print('PASS native vLLM CLI and resolved connector configuration',role,connector.__name__,ext,flush=True)
