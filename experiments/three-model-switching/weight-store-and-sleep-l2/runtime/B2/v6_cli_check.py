import argparse
import importlib
import importlib.metadata as meta
import json
import sys

from vllm.platforms import current_platform
current_platform.device_type = 'cpu'
from vllm.entrypoints.openai.api_server import make_arg_parser
from vllm.utils.argparse_utils import FlexibleArgumentParser
from vllm.distributed.kv_transfer.kv_connector.factory import KVConnectorFactory

data = json.load(open('/pd-check-plan.json'))
model, role = data['model'], data['role']
parser = make_arg_parser(FlexibleArgumentParser())
opts = parser._option_string_actions
argv = []
for name, value in data['engine'].items():
    opt = '--' + name.replace('_', '-')
    if opt not in opts:
        raise ValueError(f'option unsupported by native CLI: {opt}')
    action = opts[opt]
    if isinstance(value, bool):
        if isinstance(action, argparse.BooleanOptionalAction):
            argv.append(opt if value else '--no-' + opt[2:])
        elif value is action.const:
            argv.append(opt)
        elif value is not action.default:
            raise ValueError(f'cannot express {opt}={value}')
    elif isinstance(value, dict):
        argv.extend([opt, json.dumps(value)])
    elif isinstance(value, list):
        argv.extend([opt, *value])
    else:
        argv.extend([opt, str(value)])
args = parser.parse_args(argv)
for k in ('tensor_parallel_size','pipeline_parallel_size','max_model_len','max_num_seqs',
          'max_num_batched_tokens','gpu_memory_utilization','kv_cache_memory_bytes','enforce_eager',
          'enable_sleep_mode','enable_prefix_caching','disable_hybrid_kv_cache_manager'):
    assert getattr(args, k) == data['engine'][k], (k, getattr(args,k), data['engine'][k])
kv = args.kv_transfer_config
cls = KVConnectorFactory.get_connector_class(kv)
print('native parser OK', role, model, meta.version('vllm'), cls.__module__, flush=True)
from vllm.config import KVTransferConfig
for entry in kv.kv_connector_extra_config.get('connectors', []):
    entry = dict(entry)
    entry['engine_id'] = kv.engine_id
    connector = KVConnectorFactory.get_connector_class(KVTransferConfig(**entry))
    print('  child', connector.__module__, connector.__name__, flush=True)
module, _, name = data['engine']['worker_extension_cls'].rpartition('.')
assert getattr(importlib.import_module(module), name)
print('extension', module, name, flush=True)
