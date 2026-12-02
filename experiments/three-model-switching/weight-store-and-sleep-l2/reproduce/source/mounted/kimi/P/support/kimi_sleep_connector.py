"""Kimi vLLM 0.20.1 worker transport for a shared LMCache-driven Host KV pool."""

import hashlib
import json
import os
import time
from pathlib import Path

from lmcache.integration.vllm.lmcache_mp_connector import LMCacheMPConnector
from lmcache.v1.multiprocess.transfer_context.worker_transfer import LMCacheDrivenTransferContext
from sllm_store.v7_sleep_worker import V7SleepWorkerExtension

from glm53_sleep_ipc import send_fds


LAYERS = 61
BLOCK_TOKENS = 16
CHUNK_TOKENS = 256
FD_SOCKET = 'V11_B2_LMCACHE_FD_SOCKET'


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def group_identity(adapter):
    groups = [(g.engine_group_id, g.tokens_per_block, len(g.layer_indices))
              for g in adapter.engine_group_infos]
    require(groups == [(0, BLOCK_TOKENS, LAYERS)] and
            sorted(adapter.engine_group_infos[0].layer_indices) == list(range(LAYERS)) and
            len(adapter.kv_caches) == LAYERS and adapter.lmcache_tokens_per_chunk == CHUNK_TOKENS,
            f'Unexpected Kimi MLA transfer groups: {groups}')
    return groups


def kv_allocations():
    from vllm.device_allocator.cumem import CuMemAllocator

    return {ptr: entry.handle[1] for ptr, entry in CuMemAllocator.get_instance().pointer_to_data.items()
            if entry.tag == 'kv_cache'}


def mapping_active(allocations):
    """The older allocator does not expose an is_asleep field."""
    import torch
    from cuda.bindings import driver

    states = set()
    require(bool(allocations), 'Kimi has no CuMem KV allocations')
    with torch.cuda.device(torch.cuda.current_device()):
        for ptr in allocations:
            code, handle = driver.cuMemRetainAllocationHandle(driver.CUdeviceptr(ptr))
            if code == driver.CUresult.CUDA_SUCCESS:
                require(driver.cuMemRelease(handle) == (driver.CUresult.CUDA_SUCCESS,),
                        'Cannot release Kimi KV driver reference')
                states.add(True)
            else:
                require(code == driver.CUresult.CUDA_ERROR_INVALID_VALUE,
                        f'Unexpected Kimi CuMem mapping status: {code}')
                states.add(False)
    require(len(states) == 1, 'Kimi KV allocations are partially mapped')
    return states.pop()


def wrap_kimi_kv_caches(kv_caches, allocations, socket_path):
    from lmcache.v1.gpu_connector.kv_format.contiguity import attempt_permute_to_contiguous_view
    from lmcache.v1.platform.cuda.ipc_wrapper import VmmCudaIPCWrapper

    wrappers = []
    try:
        for name, tensor in kv_caches.items():
            view = attempt_permute_to_contiguous_view(tensor)
            ptr = view.data_ptr()
            require(view.is_contiguous() and view.nbytes > 0 and any(
                base <= ptr and ptr + view.nbytes <= base + size for base, size in allocations.items()),
                f'Kimi MLA view is outside one live CuMem KV allocation: {name}')
            wrappers.append(VmmCudaIPCWrapper(view))
        payload = [wrapper.fd_payload() for wrapper in wrappers]
        require(all(item is not None for item in payload), 'Kimi KV requires POSIX FD handles')
        send_fds(socket_path, payload)
        return wrappers, [export_id.hex() for export_id, _ in payload]
    finally:
        for wrapper in wrappers:
            wrapper.close()


class KimiSleepLMCacheConnector(LMCacheMPConnector):
    def register_kv_caches(self, kv_caches):
        from lmcache.v1.multiprocess.transfer_context import worker_transfer

        extra = self._vllm_config.kv_transfer_config.kv_connector_extra_config
        require(extra.get('lmcache.mp.use_vmm_api') is True and
                extra.get('lmcache.mp.mp_transfer_mode') == 'lmcache_driven' and
                not extra.get('lmcache.mp.isolated_ipc', False),
                'Kimi B2 requires LMCache-driven VMM with shared POSIX socket')
        self.sleep_transfers = []
        worker_transfer.wrap_kv_caches = self._wrap_kimi
        super().register_kv_caches(kv_caches)
        self._audit_transfer()

    def _wrap_kimi(self, kv_caches):
        group_identity(self.worker_adapter)
        allocations = kv_allocations()
        require(mapping_active(allocations), 'Kimi KV must be mapped before FD export')
        wrappers, exports = wrap_kimi_kv_caches(kv_caches, allocations, os.environ[FD_SOCKET])
        self.kv_exports = exports
        return wrappers

    def _audit_transfer(self):
        transfer = self.worker_adapter.transfer_ctx
        require(isinstance(transfer, LMCacheDrivenTransferContext), 'Kimi LMCache-driven context missing')
        generation = self.kv_exports[0]

        def audit(direction, send):
            def submit(request_id, key, instance_id, kv_caches, block_ids, event, blocks_in_chunk, *args, **kwargs):
                skip = kwargs.get('skip_first_n_tokens', args[0] if args else 0)
                require(len(block_ids) == 1 and blocks_in_chunk == CHUNK_TOKENS // BLOCK_TOKENS,
                        'Kimi transfer changed block-ID space')
                started = time.monotonic_ns()
                future = send(request_id, key, instance_id, kv_caches, block_ids, event, blocks_in_chunk,
                              *args, **kwargs)
                self.sleep_transfers.append((dict(
                    direction=direction, request_id=request_id, session_id=key.request_id,
                    start=key.start, end=key.end, begin_ns=started, generation=generation,
                    blocks_per_group=[len(block_ids[0])], skipped_tokens=skip), future))
                return future

            return submit

        transfer.submit_store = audit('D2H', transfer.submit_store)
        transfer.submit_retrieve = audit('H2D', transfer.submit_retrieve)


def observe_transfers(connector):
    records = []
    for row, future in connector.sleep_transfers:
        if future is not None and future.query():
            row.update(success=future.result(timeout=0) is True, end_ns=time.monotonic_ns(),
                       device_event=future.event_ is not None)
        records.append(row.copy())
    connector.sleep_transfers[:] = [(row, None if 'success' in row else future)
                                    for row, future in connector.sleep_transfers]
    return records


def pending_counts(adapter, rows):
    pending = {'D2H': set(), 'H2D': set()}
    for row in rows:
        if 'success' not in row:
            pending[row['direction']].add(row['request_id'])
    pending['D2H'].update(request_id for request_id, f in adapter.store_futures.items()
                          if not f.query())
    pending['H2D'].update(request_id for request_id, (f, _) in adapter.retrieve_futures.items()
                          if not f.query())
    return tuple(len(pending[direction]) for direction in ('D2H', 'H2D'))


def drain(connector):
    adapter = connector.worker_adapter
    deadline = time.monotonic() + 30
    while True:
        require(adapter.is_healthy and not adapter._dropped_retrieves and not adapter.error_block_ids,
                'Kimi LMCache worker lost transfer health')
        rows = observe_transfers(connector)
        require(all(row.get('success', True) for row in rows), 'A Kimi KV transfer failed')
        if pending_counts(adapter, rows) == (0, 0):
            require(all(f.result(timeout=0) is True for f in adapter.store_futures.values()) and
                    all(f.result(timeout=0) is True for f, _ in adapter.retrieve_futures.values()),
                    'A Kimi KV future failed while draining')
            return rows
        if time.monotonic() >= deadline:
            raise TimeoutError('Kimi KV transfer drain timed out')
        time.sleep(.02)


def unregister(adapter):
    with adapter._heartbeat_lock:
        heartbeat = adapter._heartbeat
        if heartbeat is not None:
            heartbeat.stop(timeout=30)
            require(heartbeat._thread is None or not heartbeat._thread.is_alive(),
                    'Kimi heartbeat did not stop before KV unregister')
        ack = adapter.req_client.unregister_kv_cache(adapter.instance_id).result(timeout=30)
        require(ack is None, f'Unexpected Kimi KV unregister acknowledgement: {ack}')
        adapter.transfer_ctx.close()
        adapter.transfer_ctx = None
        adapter._heartbeat = None


def get_kimi_sleep_connector():
    from vllm.distributed.kv_transfer import get_kv_transfer_group

    connector = get_kv_transfer_group()
    if isinstance(connector, KimiSleepLMCacheConnector):
        return connector

    from vllm.distributed.kv_transfer.kv_connector.v1.multi_connector import MultiConnector

    require(isinstance(connector, MultiConnector), 'Kimi Sleep connector is missing')
    # 多连接器模式只重绑 Kimi 的 LMCache 子连接器，不触碰 NIXL。
    children = [child for child in connector._connectors if isinstance(child, KimiSleepLMCacheConnector)]
    require(len(children) == 1, f'Expected one Kimi Sleep LMCache child, found {len(children)}')
    return children[0]


class KimiSleepWorkerExtension(V7SleepWorkerExtension):
    def sllm_sleep_kv_rebind(self, action='observe'):
        import torch

        connector = get_kimi_sleep_connector()
        adapter = connector.worker_adapter
        require(adapter.is_healthy, 'Kimi LMCache worker is unhealthy')
        groups = group_identity(adapter)
        bound = adapter.transfer_ctx is not None
        allocations = kv_allocations()
        active = mapping_active(allocations)
        old_exports = tuple(connector.kv_exports)

        if action == 'drain':
            require(bound and active, 'Kimi drain requires mapped and bound KV')
            drain(connector)
        elif action == 'unregister':
            require(bound and active, 'Kimi unregister requires mapped and bound KV')
            drain(connector)
            torch.cuda.synchronize()
            unregister(adapter)
        elif action == 'asleep':
            require(not bound and not active, 'Kimi Sleep still owns a live KV mapping')
        elif action == 'register':
            require(not bound and active, 'Kimi must wake KV before rebind')
            adapter.register_kv_caches(adapter.kv_caches, adapter.engine_group_infos, adapter._layout_hints)
            require(not set(old_exports) & set(connector.kv_exports), 'Kimi rebind reused an export ID')
            connector._audit_transfer()
            adapter._ensure_heartbeat_started()
        elif action != 'observe':
            raise ValueError(action)

        require(active or adapter.transfer_ctx is None, 'Unmapped Kimi KV still has an LMCache binding')
        views = [(name, value.data_ptr(), list(value.shape), list(value.stride()), str(value.dtype))
                 for name, value in adapter.kv_caches.items()]
        records = observe_transfers(connector)
        stores, retrieves = pending_counts(adapter, records)
        return dict(rank=self.rank, pid=os.getpid(), instance_id=adapter.instance_id,
                    process_start=Path('/proc/self/stat').read_text().rsplit(')', 1)[1].split()[19],
                    cuda_device=torch.cuda.current_device(), bound=adapter.transfer_ctx is not None,
                    asleep=not active, writer=adapter.is_kv_writer, groups=groups,
                    kv_bytes=sum(allocations.values()), export_ids=connector.kv_exports,
                    view_signature=hashlib.sha256(json.dumps(views).encode()).hexdigest(),
                    pending_stores=stores, pending_retrieves=retrieves,
                    stores=[row for row in records if row['direction'] == 'D2H'],
                    retrieves=[row for row in records if row['direction'] == 'H2D'])

    def sllm_sleep_kv_end_session(self, rank, session_id):
        if self.rank != rank:
            return None

        connector = get_kimi_sleep_connector()
        rows = drain(connector)
        require(any(row['session_id'] == session_id for row in rows), 'Kimi session has no transfer receipt')
        started = time.monotonic_ns()
        ack = connector.worker_adapter.req_client.end_session(session_id).result(timeout=30)
        require(ack is None, f'Unexpected Kimi END_SESSION acknowledgement: {ack}')
        return dict(rank=self.rank, session_id=session_id, rpc='END_SESSION', reply=ack,
                    started_ns=started, received_ns=time.monotonic_ns())
