"""Translate a frozen worker plan using the installed vLLM CLI."""
import argparse
import importlib
import importlib.metadata as meta
import json
import os
import sys


def native_argv(parser, engine):
    argv = []
    for name, value in engine.items():
        flag = '--' + name.replace('_', '-')
        action = parser._option_string_actions.get(flag)
        if action is None:
            raise ValueError(f'unsupported native vLLM option: {flag}')
        if isinstance(value, bool):
            if isinstance(action, argparse.BooleanOptionalAction):
                argv.append(flag if value else '--no-' + flag[2:])
            elif value is action.const:
                argv.append(flag)
            elif value is not action.default:
                raise ValueError(f'cannot express {flag}={value}')
        elif isinstance(value, dict):
            argv.extend([flag, json.dumps(value)])
        elif isinstance(value, list):
            argv.extend([flag, *value])
        else:
            argv.extend([flag, str(value)])
    return argv


def main():
    check_only = sys.argv[1:] == ['--check']
    if not check_only and len(sys.argv) != 1:
        raise ValueError('expected optional --check')
    if check_only:
        from vllm.platforms import current_platform
        current_platform.device_type = 'cpu'
    version = meta.version('vllm')
    if version == '0.20.1':
        from vllm.entrypoints.openai.cli_args import make_arg_parser, validate_parsed_serve_args
    elif version == '0.30.0':
        from vllm.entrypoints.launchers.cli_args import make_arg_parser, validate_parsed_serve_args
    else:
        raise ValueError(f'unexpected vLLM version {version}')
    from vllm.utils.argparse_utils import FlexibleArgumentParser
    from vllm.distributed.kv_transfer.kv_connector.factory import KVConnectorFactory
    from vllm.config import KVTransferConfig

    with open('/pd-worker.json') as stream:
        spec = json.load(stream)
    from vllm.distributed.kv_transfer.kv_connector.v1.base import SupportsHMA
    if version != {'G':'0.30.0','K':'0.20.1','D':'0.20.1'}[spec['model']] or spec['blockers']:
        raise ValueError('worker image or overlay is not eligible')
    parser = make_arg_parser(FlexibleArgumentParser())
    argv = native_argv(parser, spec['engine'])
    parsed = parser.parse_args(argv)
    if 'store_artifact' in spec:
        from vllm.plugins import load_general_plugins
        from vllm.model_executor.model_loader import _LOAD_FORMAT_TO_MODEL_LOADER

        load_general_plugins()
        loader = _LOAD_FORMAT_TO_MODEL_LOADER[parsed.load_format]
        expected = {'K':'kimi_b2_store_inplace','G':'glm53_b2_store_inplace','D':'v4_b2_store_loader'}
        if loader.__module__ != expected[spec['model']]:
            raise ValueError('Store plugin selected another loader implementation')
        if check_only and spec['model'] in ('K', 'D'):
            from sllm_store.vllm_v4_loader import check_engine_source

            check_engine_source()
        print(json.dumps(dict(store_loader=loader.__qualname__, module=loader.__module__)), flush=True)
    validate_parsed_serve_args(parsed)
    for key in ('tensor_parallel_size', 'pipeline_parallel_size', 'max_model_len', 'max_num_seqs',
                'max_num_batched_tokens', 'gpu_memory_utilization', 'kv_cache_memory_bytes',
                'enable_sleep_mode', 'enable_prefix_caching', 'disable_hybrid_kv_cache_manager', 'enforce_eager'):
        expected = spec['engine'].get(key)
        if getattr(parsed, key) != expected:
            raise ValueError(f'native parser changed {key}')
    for key in ('data_parallel_size', 'enable_expert_parallel', 'reasoning_parser',
                'tool_call_parser', 'enable_auto_tool_choice'):
        if key in spec['engine'] and getattr(parsed, key) != spec['engine'][key]:
            raise ValueError(f'native parser changed {key}')
    if 'compilation_config' in spec['engine']:
        expected_limit = spec['engine']['compilation_config'].get('max_cudagraph_capture_size')
        actual = parsed.compilation_config
        limit = actual.get('max_cudagraph_capture_size') if isinstance(actual, dict) else actual.max_cudagraph_capture_size
        if limit != expected_limit:
            raise ValueError('native parser changed the CUDA Graph capture limit')
        expected_mode = spec['engine']['compilation_config'].get('cudagraph_mode')
        if expected_mode is not None:
            mode = actual.get('cudagraph_mode') if isinstance(actual, dict) else actual.cudagraph_mode
            if getattr(mode, 'name', mode) != expected_mode:
                raise ValueError('native parser changed the CUDA Graph mode')
    if 'speculative_config' in spec['engine']:
        actual = parsed.speculative_config
        for key, expected in spec['engine']['speculative_config'].items():
            if (actual.get(key) if isinstance(actual, dict) else getattr(actual, key)) != expected:
                raise ValueError(f'native parser changed speculative_config.{key}')
    transfer = parsed.kv_transfer_config
    root = KVConnectorFactory.get_connector_class(transfer)
    children = [KVConnectorFactory.get_connector_class(KVTransferConfig(**(
        c | {'engine_id': c.get('engine_id',transfer.engine_id)})))
        for c in transfer.kv_connector_extra_config.get('connectors', [])]
    if not parsed.disable_hybrid_kv_cache_manager and not all(issubclass(c, SupportsHMA) for c in [root, *children]):
        raise ValueError('a connector would change the frozen hybrid KV geometry')
    module, _, extension = parsed.worker_extension_cls.rpartition('.')
    getattr(importlib.import_module(module), extension)
    module, _, worker = parsed.worker_cls.rpartition('.')
    measured_worker = getattr(importlib.import_module(module), worker)
    from vllm.v1.worker.gpu_worker import Worker
    if measured_worker is Worker or not issubclass(measured_worker, Worker):
        raise ValueError('native worker timing wrapper did not preserve the original worker class')
    if check_only:
        import torch
        from vllm.v1.engine.core import EngineCoreProc
        from pd_1c_control_socket import control_socket
        if not callable(getattr(EngineCoreProc, 'pd_1c_transition', None)) or not callable(control_socket):
            raise ValueError('mounted engine is missing the private Sleep transition')
        if torch.cuda.is_initialized():
            raise ValueError('CPU import initialized CUDA')
    print(json.dumps(dict(role=spec['role'], model=spec['model'], vllm=version, root=root.__qualname__,
                          children=[c.__module__+'.'+c.__qualname__ for c in children],
                          extension=parsed.worker_extension_cls, worker=parsed.worker_cls, execution='cpu_import' if check_only else 'runtime')),
          flush=True)
    if check_only:
        return
    import torch
    if torch.cuda.device_count() != 8 or not torch.cuda.is_available():
        raise ValueError('native launch requires eight CUDA devices')
    os.execv(sys.executable, [sys.executable, '-B', '-m', 'vllm.entrypoints.openai.api_server', *argv])


if __name__ == '__main__':
    main()
