"""LMCache connector overlay for the GLM-5.3 Sleep validation container."""

import hashlib
import json
import os
from pathlib import Path

from lmcache.integration.vllm.lmcache_mp_connector import LMCacheMPConnector

from glm53_sleep_ipc import wrap_with_fd_delivery


class SleepLMCacheConnector(LMCacheMPConnector):
    def register_kv_caches(self, kv_caches):
        from lmcache.v1.multiprocess.transfer_context import worker_transfer

        worker_transfer.wrap_kv_caches = wrap_with_fd_delivery
        return super().register_kv_caches(kv_caches)


def get_glm53_sleep_connector():
    from vllm.distributed.kv_transfer import get_kv_transfer_group
    from vllm.distributed.kv_transfer.kv_connector.v1.multi_connector import MultiConnector

    connector = get_kv_transfer_group()
    if isinstance(connector, SleepLMCacheConnector):
        return connector
    if isinstance(connector, MultiConnector):
        children = [child for child in connector.sub_connectors
                    if isinstance(child, SleepLMCacheConnector)]
        if len(children) == 1:
            return children[0]
    raise RuntimeError('Expected exactly one GLM-5.3 Sleep LMCache connector')


class SleepWorkerExtension:
    def glm53_sleep_rebind(self, action):
        import torch
        from vllm.device_allocator.cumem import CuMemAllocator

        adapter = get_glm53_sleep_connector().worker_adapter
        assert adapter.is_healthy and not adapter._dropped_retrieves and not adapter.error_block_ids
        assert all(f.query() and f.result(timeout=30) for f in adapter.store_futures.values())
        assert all(f.query() and f.result(timeout=30) for f, _ in adapter.retrieve_futures.values())
        allocator = CuMemAllocator.get_instance()
        weights, kv, backups = 0, {}, 0
        for ptr, entry in allocator.pointer_to_data.items():
            size = entry.handle[1]
            if entry.tag == 'kv_cache':
                kv[ptr] = (size, entry.is_asleep)
            elif entry.tag == 'weights':
                weights += size
                if entry.cpu_backup_tensor is not None:
                    assert entry.cpu_backup_tensor.nbytes == size
                    backups += size
        assert weights > 0 and kv
        views = []
        for name, value in adapter.kv_caches.items():
            ptr = value.data_ptr()
            assert any(base <= ptr < base + length for base, (length, _) in kv.items()), name
            views.append((name, ptr, list(value.shape), list(value.stride()), str(value.dtype)))
        assert len(views) == 99
        groups = [(g.engine_group_id, g.tokens_per_block, len(g.layer_indices))
                  for g in adapter.engine_group_infos]
        assert sorted(groups) == [(0, 64, 21), (0, 64, 78)], groups
        assert sorted(i for g in adapter.engine_group_infos for i in g.layer_indices) == list(range(99))
        bound = adapter.transfer_ctx is not None
        asleep = {state for _, state in kv.values()}
        assert len(asleep) == 1
        if action == 'unregister':
            assert bound and asleep == {False}
            torch.cuda.synchronize()
            adapter.req_client.unregister_kv_cache(adapter.instance_id).result(timeout=30)
            adapter.transfer_ctx.close()
            adapter.transfer_ctx = None
            bound = False
        elif action == 'register':
            assert not bound and asleep == {False}
            adapter.register_kv_caches(adapter.kv_caches, adapter.engine_group_infos, adapter._layout_hints)
            bound = True
        elif action != 'observe':
            raise ValueError(action)
        return dict(rank=self.rank, pid=os.getpid(), instance_id=adapter.instance_id,
                    process_start=Path('/proc/self/stat').read_text().rsplit(')', 1)[1].split()[19],
                    cuda_device=torch.cuda.current_device(), bound=bound, asleep=asleep == {True},
                    weights=weights, backup_bytes=backups, kv_bytes=sum(n for n, _ in kv.values()),
                    view_signature=hashlib.sha256(json.dumps(views).encode()).hexdigest(), groups=groups,
                    writer=adapter.is_kv_writer)

    def glm53_end_session(self, rank, session_id):
        if rank == self.rank:
    
            adapter = get_glm53_sleep_connector().worker_adapter
            assert adapter.req_client.end_session(session_id).result(timeout=30) is None
            return self.rank
