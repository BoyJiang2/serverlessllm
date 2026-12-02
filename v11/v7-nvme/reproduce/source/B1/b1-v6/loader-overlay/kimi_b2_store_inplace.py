"""First-load the historical Kimi Marlin Store into Sleep-owned GPU storage."""

import dataclasses
import hashlib
import importlib.metadata
import json
import math
import os
import time
from bisect import bisect_right
from pathlib import Path

import torch
from sllm_store import vllm_kimi20_loader as legacy
from sllm_store.vllm_v4_loader import check_engine_source
from vllm.distributed import get_tensor_model_parallel_rank
from vllm.model_executor.model_loader import register_model_loader
from vllm.model_executor.model_loader.base_loader import BaseModelLoader
from vllm.model_executor.model_loader.default_loader import DefaultModelLoader
from vllm.model_executor.model_loader.reload.layerwise import get_layerwise_info
from vllm.utils.torch_utils import set_default_torch_dtype

from b2_store_staging_contract import Span, confirmed_reader, tensor_signature
from glm53_b2_store_inplace import (STAGING_BYTES, fill_original_raw, owned_staging,
                                     require_time, store_client)


LOAD_FORMAT = 'sllm_kimi26_b2_postprocessed_inplace'
CONFIG_SHA256 = '85825ca6e18cbe539eb83ee09eedfb3f4222265929f06e9f535a6d9364f55899'
WEIGHTS_INDEX_SHA256 = '00a982d005d6e39b25cfcb379a7e6d57f393fc0346e70892ea4271c259c0d1e3'
STORE_INDEX_SHA256 = '859fcbe7d013c533213a59737b9e837d59dc9980ce406f305ec89615b2bd88a5'
LEGACY_SHA256 = 'a530e1bd313c849162194f4dcda2f6413f0a28f81b3f097bd58a6ae1ea598a45'
EXTENSION_SHA256 = 'bb74697fc2094b1691ab070ac9187fca3c666058587a3371cd96a1642ca01216'
PAYLOAD_BYTES = 77125095424
DTYPE_SIZE = {'torch.bfloat16': 2, 'torch.float32': 4, 'torch.int32': 4}
PACKED_LAYOUTS = {
    'w13_weight_packed': ((384, 896, 512), (384, 448, 1024)),
    'w2_weight_packed': ((384, 32, 7168), (384, 16, 14336)),
}
_quarantined_staging = {}


def expect(ok, detail):
    if not ok:
        raise ValueError(detail)


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def check_checkpoint(root, store):
    expect(root.resolve() != store.resolve(), 'Kimi model path must point to SafeTensors checkpoint')
    expect(digest(root / 'config.json') == digest(store / 'config.json') == CONFIG_SHA256,
           'Kimi source or Store config identity mismatch')
    expect(digest(root / 'model.safetensors.index.json') == WEIGHTS_INDEX_SHA256,
           'Kimi original SafeTensors index identity mismatch')


def receipt_path(rank):
    return Path('/output') / f'kimi-b2-first-store-rank-{rank}.jsonl'


def read_store_index(store, rank):
    expect(type(rank) is int and 0 <= rank < 8, f'invalid Kimi rank {rank}')
    directory = store / f'rank_{rank}'
    data_paths = sorted(directory.glob('tensor.data_*'))
    expect([p.name for p in data_paths] == [f'tensor.data_{n}' for n in range(8)] and
           all(p.is_file() and not p.is_symlink() for p in data_paths), 'Kimi payload file set mismatch')
    expect(sum(p.stat().st_size for p in data_paths) == PAYLOAD_BYTES, 'Kimi payload size mismatch')
    raw = (directory / 'tensor_index.json').read_bytes()
    expect(hashlib.sha256(raw).hexdigest() == STORE_INDEX_SHA256, 'Kimi Store index digest mismatch')
    return json.loads(raw)


def plan_kernel_index(index, payload_bytes, capacity):
    expect(capacity > 0 and payload_bytes > 0, 'invalid staging or payload capacity')
    rows, ranges = {}, []
    for name, (offset, size, shape, stride, dtype) in index.items():
        expect(dtype in DTYPE_SIZE and len(shape) == len(stride) and
               all(type(v) is int and v >= 0 for v in (*shape, *stride, offset, size)) and
               math.prod(shape) * DTYPE_SIZE[dtype] == size and offset + size <= payload_bytes,
               f'invalid indexed Kimi tensor: {name}')
        rows[name] = dict(shape=shape, stride=stride, dtype=dtype, bytes=size)
        if size:
            step = 1
            for n, s in zip(reversed(shape), reversed(stride)):
                expect(n == 1 or s == step, f'noncontiguous Kimi Store tensor: {name}')
                step *= n
            ranges.append((offset, size, name))
    batches, batch, used, end = [], [], 0, 0
    for offset, size, name in sorted(ranges):
        expect(offset >= end, f'overlapping Kimi Store tensor: {name}')
        end = offset + size
        position = 0
        while position < size:
            count = min(size - position, capacity - used)
            batch.append(Span(name, offset + position, position, used, count))
            used += count
            position += count
            if used == capacity:
                batches.append(tuple(batch))
                batch, used = [], 0
    if batch:
        batches.append(tuple(batch))
    return rows, tuple(batches)


def prepare_kernel_views(model, rows):
    """Use the qualified loader's canonical choices and preserve raw L2 metadata."""
    state = model.state_dict(keep_vars=True)
    canonical = legacy.ServerlessLLMLoader._filter_subtensors(state)
    expect(set(canonical) == set(rows), 'Kimi target canonical names differ from Store')
    ids = {id(t) for t in canonical.values()}
    expect(all(id(t) in ids for name, t in state.items() if name not in canonical),
           'unsupported distinct-object Kimi storage alias')
    expect(all('alias' not in row for row in tensor_signature(canonical, contiguous=True).values()),
           'Kimi index lists two names for one stored region')

    changes = []
    for name, tensor in canonical.items():
        row = rows[name]
        expect(str(tensor.dtype) == row['dtype'] and tensor.numel() * tensor.element_size() == row['bytes'],
               f'Kimi constructor dtype or byte coverage differs: {name}')
        geometry = (tuple(tensor.shape), tuple(tensor.stride()))
        target = (tuple(row['shape']), tuple(row['stride']))
        if geometry != target:
            module_name, _, leaf = name.rpartition('.')
            expect(leaf in PACKED_LAYOUTS and (geometry[0], target[0]) == PACKED_LAYOUTS[leaf],
                   f'unsupported Kimi constructor-to-kernel layout change: {name}')
            module = model.get_submodule(module_name)
            raw = get_layerwise_info(module).restore_metadata[0][leaf]
            expect(raw.is_meta and (tuple(raw.shape), tuple(raw.stride())) == geometry,
                   f'Kimi raw checkpoint metadata missing: {name}')
            changes.append((tensor, target, raw, geometry, name))

    with torch.no_grad():
        for tensor, (shape, stride), raw, geometry, name in changes:
            pointer = tensor.data_ptr()
            tensor.set_(tensor.untyped_storage(), tensor.storage_offset(), shape, stride)
            expect(tensor.data_ptr() == pointer and (tuple(raw.shape), tuple(raw.stride())) == geometry,
                   f'Kimi payload changed original storage or raw reload metadata: {name}')
    expect(tensor_signature(canonical, contiguous=True) == rows, 'Kimi processed layout does not match Store')
    return canonical, len(changes)


def verify_weight_pool(weights, device, staging=None):
    from vllm.device_allocator.cumem import CuMemAllocator

    allocator = CuMemAllocator.get_instance()
    ranges = sorted((pointer, pointer + allocation.handle[1])
                    for pointer, allocation in allocator.pointer_to_data.items()
                    if allocation.tag == 'weights')
    starts = [start for start, _ in ranges]
    expect(bool(ranges), 'Kimi weight CuMem pool is unavailable')
    for name, tensor in weights.items():
        if tensor.numel():
            ptr = tensor.data_ptr()
            i = bisect_right(starts, ptr) - 1
            extent = 1 + sum((n - 1) * s for n, s in zip(tensor.shape, tensor.stride()))
            expect(tensor.device == torch.device('cuda', device) and i >= 0 and
                   ptr + extent * tensor.element_size() <= ranges[i][1],
                   f'Kimi weight is outside active CuMem weight storage: {name}')
    if staging is not None:
        ptr = staging.data_ptr()
        i = bisect_right(starts, ptr) - 1
        expect(i < 0 or ptr >= ranges[i][1], 'Kimi IPC staging unexpectedly resides in CuMem')
    return len(ranges)


class KimiInplaceStoreLoader(BaseModelLoader):
    def __init__(self, load_config):
        super().__init__(load_config)
        extra = load_config.model_loader_extra_config
        expect(set(extra) == {'store'}, 'Kimi B2 loader requires only its frozen Store path')
        self.store = Path(extra['store'])
        self.native = DefaultModelLoader(dataclasses.replace(
            load_config, load_format='safetensors', model_loader_extra_config={}))

    def download_model(self, model_config):
        check_checkpoint(Path(model_config.model), self.store)

    def load_weights(self, model, model_config):
        raise NotImplementedError('Kimi Store first-load uses its own processed loader entrypoint')

    def get_all_weights(self, model_config, model):
        check_checkpoint(Path(model_config.model), self.store)
        return self.native.get_all_weights(model_config, model)

    def load_model(self, vllm_config, model_config, prefix=''):
        expect((importlib.metadata.version('vllm'), torch.__version__) == ('0.20.1', '2.11.0+cu130'),
               'Kimi Store loader requires pinned vLLM and Torch')
        expect(digest(Path(legacy.__file__)) == LEGACY_SHA256, 'Qualified Kimi loader source changed')
        check_checkpoint(Path(model_config.model), self.store)
        check_engine_source()
        expect(vllm_config.parallel_config.tensor_parallel_size == 8 and
               vllm_config.parallel_config.pipeline_parallel_size == 1 and
               model_config.quantization == 'compressed-tensors' and
               model_config.dtype == torch.bfloat16 and model_config.hf_config.model_type == 'kimi_k25',
               'Kimi Store requires the frozen BF16-input INT4 TP8 model')
        rank = get_tensor_model_parallel_rank()
        device = torch.cuda.current_device()
        deadline = int(os.environ['V11_B2_DEADLINE_NS'])
        cuda = torch.device('cuda', device)
        index = read_store_index(self.store, rank)
        rows, batches = plan_kernel_index(index, PAYLOAD_BYTES, STAGING_BYTES)
        model_path = (self.store / f'rank_{rank}').resolve().relative_to(
            Path(os.environ['STORAGE_PATH']).resolve()).as_posix()
        with receipt_path(rank).open('x') as log:
            def emit(row):
                log.write(json.dumps(dict(ns=time.monotonic_ns(), **row)) + '\n')
                log.flush()

            stage, phase = None, 'initialize'
            try:
                require_time(deadline)
                with set_default_torch_dtype(model_config.dtype), cuda:
                    model = legacy.initialize_model(vllm_config=vllm_config, model_config=model_config,
                                                    prefix=prefix).eval()
                weights, changed_shapes = prepare_kernel_views(model, rows)
                count = verify_weight_pool(weights, device)
                phase = 'receive'
                client = store_client(deadline)
                host = client.load_cpu_confirmed(model_path)
                emit(dict(status='host_confirmed', rank=rank, model_path=model_path, host_replica=host,
                          index_sha256=STORE_INDEX_SHA256, staging_bytes=STAGING_BYTES,
                          kernel_cumem_allocations=count, reshaped_packed_parameters=changed_shapes))
                stage, handle, gpu_uuid = owned_staging(device, EXTENSION_SHA256)
                verify_weight_pool(weights, device, stage)
                receive = confirmed_reader(client, model_path, gpu_uuid, handle, stage, emit)
                # The byte fill is layout-neutral. Here `rows` are already kernel format.
                fill_original_raw(rows, batches, weights, stage, receive,
                                  lambda: torch.cuda.synchronize(device), emit, deadline)
                phase = 'restored_finish'
                refs = {n: (id(t), t.data_ptr()) for n, t in weights.items()}
                with torch.no_grad():
                    legacy.finish_restored_weights(model, model_config, cuda)
                torch.cuda.synchronize(device)
                state = model.state_dict(keep_vars=True)
                expect(refs == {n: (id(state[n]), state[n].data_ptr()) for n in refs},
                       'Kimi attention finalization rebound a serialized tensor')
                verify_weight_pool({n: state[n] for n in refs}, device)
                require_time(deadline)
                emit(dict(status='complete', rank=rank, marlin_conversion='already_processed',
                          serialized_storage_unchanged=True))
                return model
            except BaseException as error:
                if stage is not None:
                    _quarantined_staging[rank] = stage
                emit(dict(status='failed', rank=rank, phase=phase, discard_worker=True,
                          staging_quarantined=stage is not None, error=repr(error)))
                raise


def monitor_tp_start():
    import faulthandler
    from functools import wraps
    import sys

    from vllm.distributed.device_communicators.shm_broadcast import MessageQueue
    from vllm.distributed.parallel_state import GroupCoordinator
    from vllm.v1.worker import gpu_worker

    initial = gpu_worker.init_worker_distributed_environment
    if getattr(initial, "_b1_kimi_tp_watch", False):
        return

    def observe(callback, stage, *, deadline=False):
        @wraps(callback)
        def run(*args, **kwargs):
            label = stage(kwargs) if callable(stage) else stage
            pid = os.getpid()
            print(f"B1_KIMI_TP pid={pid} {label} begin", file=sys.stderr, flush=True)
            if deadline:
                # The native group init can wait without returning. Preserve the stack on timeout.
                faulthandler.dump_traceback_later(180, file=sys.stderr, exit=True)
            try:
                result = callback(*args, **kwargs)
                print(f"B1_KIMI_TP pid={pid} {label} done", file=sys.stderr, flush=True)
                return result
            finally:
                if deadline:
                    faulthandler.cancel_dump_traceback_later()
        return run

    init = observe(initial, "distributed-init", deadline=True)
    init._b1_kimi_tp_watch = True
    gpu_worker.init_worker_distributed_environment = init
    GroupCoordinator.__init__ = observe(GroupCoordinator.__init__, lambda kw: "group:" + str(kw.get("group_name")))
    MessageQueue.wait_until_ready = observe(MessageQueue.wait_until_ready, "mq-ready")


def register():
    register_model_loader(LOAD_FORMAT)(KimiInplaceStoreLoader)
    if os.environ.get("KIMI_B1_TP_INIT_WATCHDOG") == "1":
        monitor_tp_start()
