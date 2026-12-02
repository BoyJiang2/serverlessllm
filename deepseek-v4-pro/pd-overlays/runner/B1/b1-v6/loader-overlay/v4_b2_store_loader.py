"""First-load V4 grouped raw state into vLLM Sleep weight allocations."""

import dataclasses
import hashlib
import json
import os
import time
from bisect import bisect_right
from pathlib import Path

import torch
from sllm_store.client import SllmStoreClient
from sllm_store.vllm_v4_loader import (
    V4GroupedStoreLoader, _GroupedRestoreSession, _NO_METHOD_OVERRIDE, file_digest,
    named_tensors, traced,
)
from vllm.device_allocator.cumem import CuMemAllocator
from vllm.model_executor.model_loader import register_model_loader
from vllm.model_executor.model_loader.default_loader import DefaultModelLoader

from b2_store_staging_contract import confirmed_reader
from v4_store_windows import copy_group


LOAD_FORMAT = 'sllm_v4_b2_inplace'
STAGING_BYTES = 256 * 2**20
COMPLETE_SHA256 = '3333fe091f345128e72ce2763484ea33f95cbca0f820552027ce2c5af35c8e21'


def verify_weight_pool(tensors, device):
    allocator = CuMemAllocator.get_instance()
    if allocator.current_tag != 'weights':
        raise ValueError('Grouped V4 Store requires the active CuMem weight scope')
    ranges = sorted((pointer, pointer + entry.handle[1])
                    for pointer, entry in allocator.pointer_to_data.items()
                    if entry.tag == 'weights' and not getattr(entry, 'is_asleep', False)
                    and entry.cpu_backup_tensor is None)
    starts = [start for start, _ in ranges]
    if not starts:
        raise ValueError('Grouped V4 Store requires active CuMem weight allocations')
    for name, tensor in tensors.items():
        if tensor.device != torch.device('cuda', device) or getattr(tensor, '_vllm_is_uva_offloaded', False):
            raise ValueError(f'Grouped V4 Store target is offloaded: {name}')
        if tensor.numel():
            pointer = tensor.data_ptr()
            index = bisect_right(starts, pointer) - 1
            extent = 1 + sum((int(n) - 1) * int(s)
                             for n, s in zip(tensor.shape, tensor.stride()))
            if index < 0 or pointer + extent * tensor.element_size() > ranges[index][1]:
                raise ValueError(f'Grouped V4 Store target is outside CuMem weights: {name}')


class _CuMemGroupedRestoreSession(_GroupedRestoreSession):
    def remaining_seconds(self):
        remaining = (self.deadline_ns - time.monotonic_ns()) / 1e9
        if remaining <= 0:
            raise TimeoutError('V4 Store first-load deadline exceeded')
        return remaining

    def begin(self):
        from sllm_store import _C

        self.deadline_ns = int(os.environ['V4_B2_STORE_DEADLINE_NS'])
        self.remaining_seconds()
        self.device = torch.cuda.current_device()
        verify_weight_pool(named_tensors(self.model), self.device)
        if (getattr(_C, 'v4_raw_restore_contract', None) != 1
                or file_digest(_C.__file__) != os.environ['V4_B2_STORE_EXTENSION_SHA256']):
            raise ValueError('V4 Store CUDA extension differs from the pinned owned allocator')
        self.client = SllmStoreClient()

        def bound(call):
            return lambda request: call(request, timeout=self.remaining_seconds())

        self.client.stub.LoadModelAsync = bound(self.client.stub.LoadModelAsync)
        self.client.stub.ConfirmModel = bound(self.client.stub.ConfirmModel)
        memory = _C.allocate_cuda_memory({self.device: STAGING_BYTES})
        self.staging = _C.restore_tensors({'staging': ([STAGING_BYTES], [1], 'torch.uint8')},
                                          memory, {self.device: {'staging': 0}})['staging']
        self.handle = _C.get_cuda_memory_handles(memory)[self.device]
        self.device_uuid = _C.get_device_uuid_map()[self.device]
        self.storage = Path(os.environ['STORAGE_PATH']).resolve()
        self.model._sllm_v4_stage = 'restoring_grouped_raw'
        self.load_group(self.groups[0])
        self.active_group = None
        for group in self.groups[1:]:
            method = self.modules[group['module']].quant_method
            previous = vars(method).get('process_weights_after_loading', _NO_METHOD_OVERRIDE)
            self.hooks.append((method, previous))
            method.process_weights_after_loading = self.wrap(group, method.process_weights_after_loading)

    @traced('grouped_store_copy', values_from=lambda args, kwargs:
            dict(rank=args[0].loader.rank, group_id=args[1]['id']))
    def load_group(self, group):
        self.active_group = group['id']
        document = self.documents[group['id']]
        rows = document['tensors']
        directory = self.loader.root / 'groups' / group['id'] / f'rank_{self.loader.rank}'
        index_bytes = (directory / 'tensor_index.json').read_bytes()
        if hashlib.sha256(index_bytes).hexdigest() != document['files']['tensor_index.json']['sha256']:
            raise ValueError('V4 grouped Store tensor index changed')
        index = json.loads(index_bytes)
        size = sum(value['bytes'] for key, value in document['files'].items()
                   if key.startswith('tensor.data_'))
        targets = {name: tensor for name, tensor in named_tensors(self.model).items() if name in rows}
        path = str(directory.resolve().relative_to(self.storage))
        self.client.load_cpu_confirmed(path)
        receive = confirmed_reader(self.client, path, self.device_uuid, self.handle, self.staging,
                                   lambda _: None)
        copy_group(rows, index, size, targets, self.staging, receive,
                   lambda: torch.cuda.synchronize(self.device))
        if group['module'] is None:
            return {}
        # Retain raw expert storage through native postprocessing's alias check.
        self.owners = {name: targets[name].detach() for name in index}
        return self.owners

    def finish(self):
        self.remaining_seconds()
        verify_weight_pool(named_tensors(self.model), self.device)
        self.staging = None
        super().finish()


class V4CuMemGroupedStoreLoader(V4GroupedStoreLoader):
    def __init__(self, load_config):
        super().__init__(load_config)
        self.native = DefaultModelLoader(dataclasses.replace(
            load_config, load_format='safetensors', model_loader_extra_config={}))

    def prepare_store(self):
        if file_digest(self.root / 'COMPLETE.json') != COMPLETE_SHA256:
            raise ValueError('V4 grouped Store artifact differs from the pinned export')
        super().prepare_store()

    def load_weights(self, model, model_config):
        if getattr(model, '_sllm_v4_stage', None) is not None:
            raise ValueError('V4 grouped Store requires fresh CuMem weights')
        self.session = _CuMemGroupedRestoreSession(self, model)
        self.session.begin()

    def get_all_weights(self, model_config, model):
        """Retain the native SafeTensors iterator for Sleep L2 checkpoint wake."""
        return self.native.get_all_weights(model_config, model)


def register():
    register_model_loader(LOAD_FORMAT)(V4CuMemGroupedStoreLoader)
