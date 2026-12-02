"""Load GLM-5.3 Store raw weights into the original vLLM sleep allocations."""

import dataclasses
import hashlib
import json
import os
import time
from bisect import bisect_right
from pathlib import Path

import torch
from sllm_store.client import SllmStoreClient
from vllm.distributed import get_tensor_model_parallel_rank
from vllm.model_executor.model_loader import register_model_loader
from vllm.model_executor.model_loader.default_loader import DefaultModelLoader

from b2_store_staging_contract import (confirmed_reader, mem_copy_chunks, plan,
                                       read_rank, tensor_signature)
from glm53_store_loader import RANKS, RawLoader, named_weights


LOAD_FORMAT = 'sllm_glm53_b2_inplace'
STAGING_BYTES = 256 * 2**20
COMPLETION_SHA256 = '91c01dcb07ee8b69e7ac393bcd1e0a639c051fd76ec64841255b654efb01175d'
_quarantined_staging = {}


def require_time(deadline_ns):
    remaining = (deadline_ns - time.monotonic_ns()) / 1e9
    if remaining <= 0:
        raise TimeoutError('GLM-5.3 Store first-load deadline exceeded')
    return remaining


def store_client(deadline_ns):
    client = SllmStoreClient()

    def bound(call):
        def invoke(request):
            return call(request, timeout=require_time(deadline_ns))
        return invoke

    client.stub.LoadModelAsync = bound(client.stub.LoadModelAsync)
    client.stub.ConfirmModel = bound(client.stub.ConfirmModel)
    return client


def owned_staging(device, extension_sha256):
    from sllm_store import _C

    if getattr(_C, 'v4_raw_restore_contract', None) != 1:
        raise RuntimeError('Store CUDA extension lacks owned allocation contract')
    if hashlib.sha256(Path(_C.__file__).read_bytes()).hexdigest() != extension_sha256:
        raise ValueError('Store CUDA extension does not match the export identity')
    # This extension uses ordinary cudaMalloc outside PyTorch's active CuMem pool.
    memory = _C.allocate_cuda_memory({device: STAGING_BYTES})
    tensor = _C.restore_tensors({'staging': ([STAGING_BYTES], [1], 'torch.uint8')},
                                memory, {device: {'staging': 0}})['staging']
    return tensor, _C.get_cuda_memory_handles(memory)[device], _C.get_device_uuid_map()[device]


def verify_cumem_weights(weights, device, staging=None):
    from vllm.device_allocator.cumem import CuMemAllocator

    allocator = CuMemAllocator.get_instance()
    ranges = sorted((pointer, pointer + allocation.handle[1])
                    for pointer, allocation in allocator.pointer_to_data.items()
                    if allocation.tag == 'weights' and not allocation.is_asleep)
    starts = [start for start, _ in ranges]
    if not ranges:
        raise ValueError('No active CuMem weight allocations')
    for name, tensor in weights.items():
        if not tensor.numel():
            continue
        if tensor.device != torch.device('cuda', device):
            raise ValueError(f'Unexpected weight device for {name}')
        pointer = tensor.data_ptr()
        index = bisect_right(starts, pointer) - 1
        extent = 1 + sum((n - 1) * s for n, s in zip(tensor.shape, tensor.stride()))
        if index < 0 or pointer + extent * tensor.element_size() > ranges[index][1]:
            raise ValueError(f'Weight is outside active CuMem weights: {name}')
    if staging is not None:
        index = bisect_right(starts, staging.data_ptr()) - 1
        if index >= 0 and staging.data_ptr() < ranges[index][1]:
            raise ValueError('Ordinary CUDA staging unexpectedly uses CuMem weight storage')
    return len(ranges)


def fill_original_raw(rows, batches, weights, staging, receive, sync, emit, deadline_ns):
    """Fill original raw tensors through confirmed transfers, with no rebinding."""
    if tensor_signature(weights, contiguous=True) != rows:
        raise ValueError('Original raw weight layout or alias mismatch')
    if (staging.dtype != torch.uint8 or staging.ndim != 1 or not staging.is_contiguous()
            or any(t.device != staging.device for t in weights.values())):
        raise ValueError('Staging and original raw destination are incompatible')
    canonical = {name: row['bytes'] for name, row in rows.items()
                 if row['bytes'] and 'alias' not in row}
    if any(t.untyped_storage().data_ptr() == staging.untyped_storage().data_ptr()
           for n, t in weights.items() if n in canonical):
        raise ValueError('Staging aliases an original raw destination')
    coverage = dict.fromkeys(canonical, 0)
    for batch in batches:
        cursor = 0
        for span in batch:
            if (span.name not in canonical or span.parameter != coverage[span.name]
                    or span.staging != cursor or span.size <= 0
                    or span.size + span.parameter > canonical[span.name]):
                raise ValueError(f'Invalid staged coverage for {span.name}')
            coverage[span.name] += span.size
            cursor += span.size
        if not cursor or cursor > staging.numel():
            raise ValueError('Invalid staging batch size')
    if coverage != canonical:
        raise ValueError('Incomplete original raw coverage')
    refs = {name: (id(t), t.data_ptr()) for name, t in weights.items()}
    copied, batch_index, phase = 0, None, 'receive'
    try:
        with torch.no_grad():
            for batch_index, batch in enumerate(batches):
                phase = 'receive'
                require_time(deadline_ns)
                receive(batch_index, mem_copy_chunks(batch), staging)
                phase = 'copy_raw'
                for span in batch:
                    raw = weights[span.name].detach().reshape(-1).view(torch.uint8)
                    raw.narrow(0, span.parameter, span.size).copy_(
                        staging.narrow(0, span.staging, span.size))
                sync()
                copied += sum(span.size for span in batch)
                emit(dict(status='batch_copied', batch=batch_index, copied_bytes=copied))
        if refs != {name: (id(t), t.data_ptr()) for name, t in weights.items()}:
            raise RuntimeError('Original raw parameter identity or storage changed')
    except BaseException as error:
        emit(dict(status='failed', phase=phase, batch=batch_index, copied_bytes=copied,
                  staging_completion_unknown=phase == 'receive', discard_worker=True,
                  error=repr(error)))
        raise
    emit(dict(status='raw_complete', copied_bytes=copied, batches=len(batches),
              raw_storage_unchanged=True))


def emit_receipt(stream, data):
    stream.write(json.dumps(dict(ns=time.monotonic_ns(), **data)) + '\n')
    stream.flush()


def receipt_path(rank):
    return Path('/output') / f'glm53-b2-first-store-rank-{rank}.jsonl'


class InplaceStoreLoader(RawLoader):
    def __init__(self, load_config):
        super().__init__(load_config)
        self.native = DefaultModelLoader(dataclasses.replace(
            load_config, load_format='safetensors', model_loader_extra_config={}))

    def load_weights(self, model, model_config):
        rank = get_tensor_model_parallel_rank()
        deadline_ns = int(os.environ['GLM53_DEADLINE_NS'])
        with receipt_path(rank).open('x') as stream:
            emit = lambda data: emit_receipt(stream, data)
            stage = None
            try:
                require_time(deadline_ns)
                raw_complete = (self.root / 'COMPLETE.json').read_bytes()
                if hashlib.sha256(raw_complete).hexdigest() != COMPLETION_SHA256:
                    raise ValueError('GLM-5.3 Store COMPLETE identity mismatch')
                completion = json.loads(raw_complete)
                if (completion['identity'] != self.identity or
                        sorted(r['rank'] for r in completion['ranks']) != list(range(RANKS))):
                    raise ValueError('GLM-5.3 Store rank cohort mismatch')
                state, index, size = read_rank(self.root, rank, completion)
                weights = named_weights(model)
                if tensor_signature(weights, contiguous=True) != state['tensors']:
                    raise ValueError(f'Original raw layout or alias mismatch for rank {rank}')
                batches = plan(state, index, rank, self.identity, size, STAGING_BYTES)
                device = torch.cuda.current_device()
                allocations = verify_cumem_weights(weights, device)
                path = str((self.root / f'rank_{rank}').resolve().relative_to(
                    Path(os.environ['STORAGE_PATH']).resolve()))
                client = store_client(deadline_ns)
                host_uuid = client.load_cpu_confirmed(path)
                emit(dict(status='host_confirmed', rank=rank, model_path=path, host_replica=host_uuid,
                          store_sha256=COMPLETION_SHA256, rank_payload_bytes=size,
                          staging_bytes=STAGING_BYTES, raw_cumem_allocations=allocations))
                stage, handle, device_uuid = owned_staging(device, self.identity['extension_sha256'])
                verify_cumem_weights(weights, device, stage)
                receive = confirmed_reader(client, path, device_uuid, handle, stage, emit)
                fill_original_raw(state['tensors'], batches, weights, stage, receive,
                                  lambda: torch.cuda.synchronize(device), emit, deadline_ns)
            except BaseException as error:
                if stage is not None:
                    # A failed RPC can leave the Store holding an open IPC mapping.
                    _quarantined_staging[rank] = stage
                emit(dict(status='aborted', rank=rank, discard_worker=True,
                          staging_quarantined=stage is not None, error=repr(error)))
                raise

    def load_model(self, vllm_config, model_config, prefix=''):
        # The base loader owns creation, raw loading and native postprocessing order.
        rank = get_tensor_model_parallel_rank()
        try:
            model = super().load_model(vllm_config, model_config, prefix)
            allocations = verify_cumem_weights(named_weights(model), torch.cuda.current_device())
            require_time(int(os.environ['GLM53_DEADLINE_NS']))
        except BaseException as error:
            with receipt_path(rank).open('a') as stream:
                emit_receipt(stream, dict(status='native_load_failed', rank=rank,
                                          discard_worker=True, error=repr(error)))
            raise
        with receipt_path(rank).open('a') as stream:
            emit_receipt(stream, dict(status='native_postprocess_complete',
                                      kernel_cumem_allocations=allocations))
        return model

    def get_all_weights(self, model_config, model):
        """Original SafeTensors checkpoint iterator for native Sleep L2 wake."""
        return self.native.get_all_weights(model_config, model)


def register():
    register_model_loader(LOAD_FORMAT)(InplaceStoreLoader)
