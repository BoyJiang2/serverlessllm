"""Worker-only NIXL rebinding for the frozen vLLM 0.20.1 Kimi TP8 probe."""

import hashlib
import json
import os


def require(value, message):
    if not value:
        raise RuntimeError(message)


def quiet(worker):
    with worker._handshake_lock:
        counts = {name: len(getattr(worker, name)) for name in (
            '_recving_transfers', '_recving_metadata', '_reqs_to_send', '_reqs_to_process',
            'consumer_notification_counts_by_req', '_handshake_futures',
            '_failed_recv_reqs', '_invalid_block_ids',
        )}
        counts['ready_requests'] = worker._ready_requests.qsize()
    require(not any(counts.values()), f'NIXL worker still owns request state: {counts}')
    return counts


def layout(views):
    return hashlib.sha256(json.dumps([
        (name, tensor.data_ptr(), tuple(tensor.shape), tuple(tensor.stride()),
         str(tensor.dtype), str(tensor.device)) for name, tensor in views.items()
    ]).encode()).hexdigest()


def verify_mapped(views):
    """Check that registered views still lie in live, mapped CuMem KV allocations."""
    import torch
    from cuda.bindings import driver
    from vllm.device_allocator.cumem import CuMemAllocator

    pools = {ptr: data.handle[1] for ptr, data in CuMemAllocator.get_instance().pointer_to_data.items()
             if data.tag == 'kv_cache'}
    owners = set()
    for name, tensor in views.items():
        address = tensor.data_ptr()
        stride = tensor.stride()
        require(tensor.device.type == 'cuda' and tensor.numel() > 0 and all(s >= 0 for s in stride),
                f'Unsupported NIXL KV view: {name}')
        span = (1 + sum((n - 1)*s for n, s in zip(tensor.shape, stride))) * tensor.element_size()
        backing, = (ptr for ptr, size in pools.items() if ptr <= address and address+span <= ptr+size)
        owners.add(backing)
    require(bool(owners), 'No CuMem KV allocations were matched')
    with torch.cuda.device(torch.cuda.current_device()):
        for ptr in owners:
            code, handle = driver.cuMemRetainAllocationHandle(driver.CUdeviceptr(ptr))
            require(code == driver.CUresult.CUDA_SUCCESS, f'KV mapping is unavailable: {code}')
            require(driver.cuMemRelease(handle) == (driver.CUresult.CUDA_SUCCESS,),
                    'Cannot release the inspected CuMem reference')
    return len(owners)


def metadata(worker):
    payload = worker.xfer_handshake_metadata
    require(payload is not None and bool(payload.agent_metadata_bytes), 'Missing NIXL handshake metadata')
    return dict(compatibility_hash=payload.compatibility_hash,
                agent_metadata_sha256=hashlib.sha256(payload.agent_metadata_bytes).hexdigest())


def new_transport(config, engine_id, kv_cache_config):
    from vllm.config import set_current_vllm_config
    from vllm.distributed.kv_transfer.kv_connector.v1.nixl.worker import NixlConnectorWorker

    with set_current_vllm_config(config):
        return NixlConnectorWorker(config, engine_id, kv_cache_config)


class PDKimiNixlRebindWorkerExtension:
    _pd_nixl_group_count = 1
    _pd_nixl_view_count = None

    def pd_nixl_worker_rebind(self, action, epoch):
        """Run with both ingress and the scheduler fenced by the run controller."""
        from vllm.distributed.kv_transfer import get_kv_transfer_group
        from vllm.distributed.kv_transfer.kv_connector.v1.nixl.connector import NixlConnector

        outer = get_kv_transfer_group()
        children = getattr(outer, '_connectors', (outer,))
        require(not outer.has_connector_metadata() and
                all(not child.has_connector_metadata() for child in children),
                'Worker connector metadata is still bound')
        nixl, = (child for child in children if isinstance(child, NixlConnector))
        require(nixl.connector_scheduler is None, 'This RPC only runs on worker connectors')
        siblings = tuple(child for child in children if child is not nixl)
        if action == 'detach':
            return self._pd_nixl_detach(nixl, siblings, epoch)
        if action == 'attach':
            return self._pd_nixl_attach(nixl, siblings, epoch)
        raise ValueError(action)

    def _pd_nixl_detach(self, nixl, siblings, epoch):
        require(not getattr(self, '_pd_nixl_pending', None) and type(epoch) is int
                and epoch == getattr(self, '_pd_nixl_epoch', 0)+1, 'Unexpected NIXL detach epoch')
        old = nixl.connector_worker
        require(old is not None and old.engine_id == nixl.engine_id and old.world_size == 8
                and old.use_mla and not old._has_mamba and old.kv_buffer_device == 'cuda'
                and not old.use_host_buffer and len(old.kv_cache_config.kv_cache_groups) == self._pd_nixl_group_count,
                'Unsupported NIXL worker geometry')
        views = dict(old.device_kv_caches)
        require(self._pd_nixl_view_count is None or len(views) == self._pd_nixl_view_count,
                'Unexpected number of NIXL KV views')
        before = metadata(old)
        counts = quiet(old)
        allocations = verify_mapped(views)
        state = dict(epoch=epoch, pid=os.getpid(), tp_rank=old.tp_rank, connector=nixl,
                     siblings=siblings, views=views, view_sha256=layout(views),
                     config=old.vllm_config, kv_cache_config=old.kv_cache_config,
                     engine_id=old.engine_id, num_blocks=old.num_blocks, block_size=old.block_size,
                     cross_layer=old.transfer_topo.cross_layers_blocks, old_metadata=before,
                     failed=True)
        self._pd_nixl_pending = state
        # Do not hold _handshake_lock: callbacks acquire it during executor shutdown.
        old._handshake_initiation_executor.shutdown(wait=True)
        quiet(old)
        old.shutdown()
        for name in ('_registered_descs', 'src_xfer_handles_by_block_size',
                     'src_xfer_handles_by_tp_ratio', 'dst_xfer_side_handles', '_remote_agents'):
            require(not getattr(old, name), f'NIXL did not release {name}')
        require(nixl.connector_worker is old, 'NIXL worker identity changed during detach')
        nixl.connector_worker = None
        state['failed'] = False
        return dict(action='detach', epoch=epoch, worker_pid=state['pid'], rank=state['tp_rank'],
                    engine_id=state['engine_id'], num_views=len(views), mapped_allocations=allocations,
                    view_sha256=state['view_sha256'], cross_layer=state['cross_layer'],
                    pending=counts, old_metadata=before, sibling_objects=[id(x) for x in siblings])

    def _pd_nixl_attach(self, nixl, siblings, epoch):
        state = getattr(self, '_pd_nixl_pending', None)
        require(state is not None and not state['failed'] and type(epoch) is int and epoch == state['epoch']
                and state['pid'] == os.getpid() and state['connector'] is nixl
                and nixl.connector_worker is None
                and len(siblings) == len(state['siblings'])
                and all(a is b for a, b in zip(siblings, state['siblings'])),
                'NIXL attach has no matching completed detach')
        state['failed'] = True
        views = state['views']
        require(layout(views) == state['view_sha256'], 'NIXL KV view changed across Sleep')
        allocations = verify_mapped(views)
        worker = new_transport(state['config'], state['engine_id'], state['kv_cache_config'])
        try:
            worker.bind_request_epoch(epoch)
            # The packed-cache entry point originally calls this with its saved single-layer mapping.
            worker.register_kv_caches(views)
            current = metadata(worker)
            require(current['compatibility_hash'] == state['old_metadata']['compatibility_hash']
                    and current['agent_metadata_sha256'] != state['old_metadata']['agent_metadata_sha256']
                    and worker.transfer_topo.cross_layers_blocks == state['cross_layer']
                    and worker.tp_rank == state['tp_rank'] and worker.engine_id == state['engine_id']
                    and worker.num_blocks == state['num_blocks'] and worker.block_size == state['block_size'],
                    'NIXL rebind changed geometry or retained the previous native agent')
            quiet(worker)
        except Exception as error:
            try:
                worker.shutdown()
            except Exception as cleanup:
                error.add_note(f'New NIXL worker cleanup failed: {cleanup!r}')
            raise
        nixl.connector_worker = worker
        self._pd_nixl_epoch = epoch
        self._pd_nixl_pending = None
        return dict(action='attach', epoch=epoch, worker_pid=os.getpid(), rank=worker.tp_rank,
                    engine_id=worker.engine_id, num_views=len(views), mapped_allocations=allocations,
                    view_sha256=state['view_sha256'], cross_layer=state['cross_layer'],
                    request_epoch=epoch, new_metadata=current, sibling_objects=[id(x) for x in siblings],
                    agent_metadata_hex=worker.xfer_handshake_metadata.agent_metadata_bytes.hex())


class PDV4DecodeWorkerExtension(PDKimiNixlRebindWorkerExtension):
    _pd_nixl_group_count = 5
    _pd_nixl_view_count = 243
