"""Bind V4's existing HMA connector to CuMem across native Sleep."""

import hashlib
import json
import os
import time
from pathlib import Path

import torch
from lmcache.integration.vllm.lmcache_mp_connector import LMCacheMPConnector as HMAConnector
from lmcache.v1.gpu_connector.kv_format.contiguity import attempt_permute_to_contiguous_view
from lmcache.v1.multiprocess.transfer_context import worker_transfer
from lmcache.v1.platform.cuda.vmm_ipc import is_use_vmm_api
from sllm_store.v7_sleep_worker import V7SleepWorkerExtension
from vllm.distributed.kv_transfer import get_kv_transfer_group

from v4_sleep_transport import wrap_v4_kv_caches


# Historical V4 TP8 worker + server registration for B1 ...144041Z.
# Engine group, logical tokens, SWA tokens, layers, physical slots, width, stride, dtype.
GEOMETRY = (
    (0, 256, -1, 31, 2, 584, 1728, 'torch.uint8'),
    (0, 256, -1, 30, 64, 132, 8640, 'torch.uint8'),
    (0, 256, -1, 30, 64, 584, 37440, 'torch.uint8'),
    (1, 64, 128, 31, 64, 584, 37440, 'torch.uint8'),
    (2, 64, 128, 30, 64, 584, 37440, 'torch.uint8'),
    (3, 8, 128, 31, 8, 1024, 9360, 'torch.float32'),
    (4, 4, 8, 30, 4, 512, 2160, 'torch.float32'),
    (4, 4, 8, 30, 4, 2048, 9360, 'torch.float32'),
)


def verify_layout(tensors, groups):
    if len(tensors) != 243 or len(groups) != len(GEOMETRY):
        raise ValueError('V4 requires 243 KV views and eight HMA transfer groups')
    indices = sorted(i for group in groups for i in group.layer_indices)
    if indices != list(range(len(tensors))):
        raise ValueError('V4 HMA groups must partition the original ordered views')
    views = [(name, attempt_permute_to_contiguous_view(value)) for name, value in tensors.items()]
    counts = {tensor.shape[0] for _, tensor in views}
    if len(counts) != 1 or next(iter(counts)) <= 0:
        raise ValueError('V4 HMA views do not share one valid physical block count')
    for group, expected in zip(groups, GEOMETRY, strict=True):
        engine, logical, sw, layers, slots, size, stride0, dtype = expected
        if (group.engine_group_id, group.tokens_per_block, group.sw_size_tokens,
                len(group.layer_indices)) != (engine, logical, sw, layers):
            raise ValueError(f'Unexpected V4 logical KV group or SWA window: {group}')
        for i in group.layer_indices:
            name, tensor = views[i]
            actual = (tuple(tensor.shape[1:]), tuple(tensor.stride()), str(tensor.dtype))
            expected_view = ((slots, size), (stride0, size, 1), dtype)
            if actual != expected_view:
                raise ValueError(f'Unexpected V4 physical KV view: {name}, got {actual}, expected {expected_view}')
    signature = [(name, t.data_ptr(), tuple(t.shape), tuple(t.stride()), str(t.dtype))
                 for name, t in views]
    return hashlib.sha256(json.dumps(signature).encode()).hexdigest()


def kv_mapping_active():
    from cuda.bindings import driver
    from vllm.device_allocator.cumem import CuMemAllocator

    states = set()
    with torch.cuda.device(torch.cuda.current_device()):
        for ptr, entry in CuMemAllocator.get_instance().pointer_to_data.items():
            if entry.tag != 'kv_cache':
                continue
            code, handle = driver.cuMemRetainAllocationHandle(driver.CUdeviceptr(ptr))
            if code == driver.CUresult.CUDA_SUCCESS:
                if driver.cuMemRelease(handle) != (driver.CUresult.CUDA_SUCCESS,):
                    raise RuntimeError('Cannot release the V4 KV mapping probe reference')
                states.add(True)
            elif code == driver.CUresult.CUDA_ERROR_INVALID_VALUE:
                states.add(False)
            else:
                raise RuntimeError(f'Unexpected V4 CuMem mapping status: {code}')
    if len(states) != 1:
        raise RuntimeError('V4 KV allocations are absent or partially mapped')
    return states.pop()


class LMCacheMPConnector(HMAConnector):
    def register_kv_caches(self, kv_caches):
        if (not is_use_vmm_api() or self.worker_adapter._mp_transfer_mode != 'lmcache_driven'
                or self.worker_adapter.lmcache_tokens_per_chunk != 256):
            raise ValueError('V4 Sleep requires VMM IPC with LMCache-driven 256-token chunks')

        def wrap(tensors):
            verify_layout(tensors, self.worker_adapter.engine_group_infos)
            wrappers = wrap_v4_kv_caches(tensors)
            exported = [item.handle for item in wrappers]
            if (len(exported) != len(tensors) or len(set(exported)) != len(wrappers)
                    or any(type(handle) is not bytes or len(handle) != 16 for handle in exported)):
                raise RuntimeError('V4 PD requires distinct VMM export identifiers')
            self._pd_v4_export_ids = [handle.hex() for handle in exported]
            return wrappers

        worker_transfer.wrap_kv_caches = wrap  # Runs only in the dedicated V4 worker.
        return super().register_kv_caches(kv_caches)


def pd_v4_lmcache_child():
    from vllm.distributed.kv_transfer.kv_connector.v1.multi_connector import MultiConnector
    from vllm.distributed.kv_transfer.kv_connector.v1.nixl.connector import NixlConnector

    outer = get_kv_transfer_group()
    if isinstance(outer, LMCacheMPConnector):
        return outer
    if not isinstance(outer, MultiConnector):
        raise RuntimeError('Unexpected V4 KV connector')
    children = tuple(outer._connectors)
    lmcache = [item for item in children if isinstance(item, LMCacheMPConnector)]
    nixl = [item for item in children if isinstance(item, NixlConnector)]
    if len(children) != 2 or len(lmcache) != 1 or len(nixl) != 1:
        raise RuntimeError('V4 PD requires one original LMCache child and one NIXL child')
    return lmcache[0]


class V4SleepWorkerExtension(V7SleepWorkerExtension):
    def _v4_sleep_audit(self, transfer):
        self._v4_transfer = transfer
        self._v4_original_methods = {}
        for op in ('store', 'retrieve'):
            attribute = f'submit_{op}'
            original = getattr(transfer, attribute)
            self._v4_original_methods[attribute] = original

            def audit(request_id, key, instance_id, kv_caches, block_ids, event,
                      blocks_in_chunk, *args, original=original, op=op, **kwargs):
                if len(block_ids) != len(GEOMETRY):
                    raise ValueError('V4 transfer lost HMA block-ID groups')
                started_ns = time.monotonic_ns()
                future = original(request_id, key, instance_id, kv_caches, block_ids,
                                  event, blocks_in_chunk, *args, **kwargs)
                self._v4_pending.append((future, dict(
                    op=op, request_id=request_id, session_id=key.request_id,
                    start=key.start, end=key.end, started_ns=started_ns,
                    skip_first_n_tokens=kwargs.get('skip_first_n_tokens', args[0] if args else 0),
                    blocks_per_group=[len(ids) for ids in block_ids],
                    block_ids_per_group=[list(ids) for ids in block_ids],
                    valid_block_ids_per_group=[[block_id for block_id in ids if block_id != 0]
                                               for ids in block_ids],
                )))
                return future

            setattr(transfer, attribute, audit)

    def _v4_sleep_collect(self, adapter, deadline=None):
        remaining = []
        for future, row in self._v4_pending:
            if deadline is not None:
                while not future.query() and time.monotonic() < deadline:
                    time.sleep(.02)
            if not future.query():
                remaining.append((future, row))
                continue
            result = future.result(timeout=0)
            self._v4_completed.append(dict(row, success=result is True,
                                           cuda_completion_event=future.event_ is not None,
                                           observed_complete_ns=time.monotonic_ns()))
        self._v4_pending = remaining
        if not adapter.is_healthy or adapter.error_block_ids or adapter._dropped_retrieves:
            raise RuntimeError('V4 LMCache reported unhealthy or failed retrieval')
        if any(not row['success'] for row in self._v4_completed):
            raise RuntimeError('A V4 LMCache transfer failed')

    def sllm_v4_sleep_kv(self, action='observe'):
        """Invoke on the same idle worker before Sleep or after native KV wake."""
        if action not in ('observe', 'unregister', 'register'):
            raise ValueError(f'Unknown V4 Sleep KV action: {action}')
        if not self.model_config.enable_sleep_mode:
            raise ValueError('V4 native Sleep is disabled')
        if getattr(self, '_v4_transition_uncertain', False):
            raise RuntimeError('Previous V4 KV registration transition did not complete')
        started_ns = time.monotonic_ns()
        adapter = pd_v4_lmcache_child().worker_adapter
        parallel = adapter.parallel_strategy
        if (parallel.vllm_world_size, parallel.vllm_worker_id, parallel.tp_size,
                parallel.pp_size, parallel.n_servers, parallel.dcp_size) != (8, self.rank, 8, 1, 1, 1):
            raise ValueError('V4 Sleep requires the original single-server TP8 worker rank')
        identity = (self.rank, os.getpid(), adapter.instance_id)
        signature = verify_layout(adapter.kv_caches, adapter.engine_group_infos)
        transfer = adapter.transfer_ctx
        if not hasattr(self, '_v4_identity'):
            if action != 'observe' or not isinstance(transfer, worker_transfer.LMCacheDrivenTransferContext):
                raise RuntimeError('Observe initial V4 registration before starting KV requests')
            self._v4_identity, self._v4_view_signature = identity, signature
            self._v4_completed, self._v4_pending = [], []
            self._v4_registration_epoch = 0
            self._v4_sleep_audit(transfer)
        if identity != self._v4_identity or signature != self._v4_view_signature:
            raise RuntimeError('V4 Sleep changed the original worker or KV allocation views')
        if transfer is not self._v4_transfer:
            raise RuntimeError('Unexpected V4 LMCache context replacement')
        active = kv_mapping_active()
        if not active and (action != 'observe' or transfer is not None):
            raise RuntimeError('V4 KV must be mapped for an LMCache registration transition')

        if action == 'unregister':
            if transfer is None:
                raise RuntimeError('V4 LMCache worker is already unregistered')
            self._v4_sleep_collect(adapter, deadline=time.monotonic() + 30)
            futures = (*adapter.store_futures.values(), *(f for f, _ in adapter.retrieve_futures.values()))
            if self._v4_pending or any(not future.query() or future.result(timeout=0) is not True
                                       for future in futures):
                raise RuntimeError('V4 LMCache transfers did not drain')
            with adapter._heartbeat_lock:
                if (heartbeat := adapter._heartbeat) is not None:
                    heartbeat.stop(timeout=30)
                    if heartbeat._thread is not None and heartbeat._thread.is_alive():
                        raise RuntimeError('V4 LMCache heartbeat did not stop before unregister')
                    adapter._heartbeat = None
            if adapter.transfer_ctx is not transfer or not adapter.is_healthy:
                raise RuntimeError('V4 LMCache changed during pre-sleep drain')
            torch.cuda.synchronize()
            self._v4_transition_uncertain = True
            if adapter.req_client.unregister_kv_cache(adapter.instance_id).result(timeout=30) is not None:
                raise RuntimeError('Unexpected V4 LMCache unregister response')
            for attribute, original in self._v4_original_methods.items():
                setattr(transfer, attribute, original)
            self._v4_original_methods.clear()
            transfer.close()
            adapter.transfer_ctx = self._v4_transfer = None
            self._v4_transition_uncertain = False
        elif action == 'register':
            if transfer is not None or adapter._heartbeat is not None or not adapter.is_healthy:
                raise RuntimeError('V4 LMCache did not complete pre-sleep unregistration')
            self._v4_transition_uncertain = True
            adapter.register_kv_caches(adapter.kv_caches, adapter.engine_group_infos, adapter._layout_hints)
            transfer = adapter.transfer_ctx
            if not isinstance(transfer, worker_transfer.LMCacheDrivenTransferContext):
                raise RuntimeError('V4 LMCache did not restore its original transfer mode')
            self._v4_sleep_audit(transfer)
            self._v4_registration_epoch += 1
            self._v4_transition_uncertain = False

        self._v4_sleep_collect(adapter)
        process_start = Path('/proc/self/stat').read_text().rsplit(')', 1)[1].split()[19]
        return dict(rank=self.rank, pid=os.getpid(), process_start=process_start,
                    instance_id=adapter.instance_id, view_signature=signature, groups=GEOMETRY,
                    action=action, bound=adapter.transfer_ctx is not None, asleep=not active,
                    writer=adapter.is_kv_writer,
                    registration_epoch=self._v4_registration_epoch,
                    pending=len(self._v4_pending), started_ns=started_ns, finished_ns=time.monotonic_ns(),
                    stores=[row for row in self._v4_completed if row['op'] == 'store'],
                    retrieves=[row for row in self._v4_completed if row['op'] == 'retrieve'])

    def sllm_sleep_kv_end_session(self, rank, session_id):
        if self.rank != rank:
            return None
        state = self.sllm_v4_sleep_kv()
        if (not state['bound'] or state['pending']
                or not any(row['session_id'] == session_id for row in state['stores'] + state['retrieves'])):
            raise RuntimeError('Expected an exact completed V4 cache session')
        adapter = pd_v4_lmcache_child().worker_adapter
        if adapter.req_client.end_session(session_id).result(timeout=30) is not None:
            raise RuntimeError('Unexpected V4 LMCache END_SESSION response')
        return dict(rank=rank, session_id=session_id, rpc='END_SESSION', reply=None)
