"""LMCache MP with shared CuMem fd delivery and B2 transfer receipts."""

import json
import os
import runpy
import threading
import time
import urllib.request
from pathlib import Path


def append(path, record):
    with path.open('a') as stream:
        stream.write(json.dumps(record) + '\n')


def key_record(key):
    return dict(chunk_hash_hex=key.chunk_hash.hex(), model_name=key.model_name, kv_rank=key.kv_rank,
                object_group_id=key.object_group_id, cache_salt=key.cache_salt)


def log_commits(path, event):
    append(path, dict(ns=time.monotonic_ns(), event_wall_s=event.timestamp,
                      committed=[key_record(key) for key in event.metadata['succeeded_keys']],
                      failed=[key_record(key) for key in event.metadata['failed_keys']]))


def clear_model_keys(base_url, model, keys, *, timeout=90):
    assert keys and all(key['model_name'] == model for key in keys), (model, keys)
    signatures = {json.dumps(key, sort_keys=True) for key in keys}
    assert len(signatures) == len(keys), 'Duplicate object keys cannot prove deletion coverage'
    request = urllib.request.Request(
        base_url + '/cache/objects',
        data=json.dumps(dict(tier='l1', force=False, keys=keys)).encode(),
        headers={'Content-Type': 'application/json'}, method='DELETE',
    )
    with urllib.request.urlopen(request, timeout=timeout) as response:
        result = json.load(response)
    assert result['ok'] and result['skipped'] == 0 and result['deleted'] == len(keys), result
    return result


def log_l1_pin(manager):
    # The fixed-size lazy allocator records only successful CUDA host registrations.
    try:
        config = manager._l1_config.memory_config
        allocator = manager._l1_manager._memory_manager._allocator
        size = config.size_in_bytes
        if not (config.use_lazy and type(allocator).__name__ == 'LazyMemoryAllocator' and
                0 < size == config.init_size_in_bytes == allocator._curr_size == allocator._final_size):
            return
        base = allocator.get_underlying_buffer().data_ptr()
        ranges = [(ptr - base, length) for ptr, length in allocator._pin_record]
    except AttributeError:
        return
    print('V11_L1_PIN ' + json.dumps(dict(ns=time.monotonic_ns(), pid=os.getpid(),
                                        configured_bytes=size, registered_ranges=ranges)), flush=True)


def instrument(output, storage_manager, events, transfer):
    init = storage_manager.__init__
    original_stage = transfer.downsample_and_stage_block_ids
    original_copy = transfer.transfer_kv_per_object_group
    staged = threading.local()

    def init_with_observer(manager, *args, **kwargs):
        init(manager, *args, **kwargs)
        log_l1_pin(manager)
        bus = manager._event_bus
        bus.subscribe(events.SM_WRITE_FINISHED, lambda event: log_commits(output / 'host-commits.jsonl', event))
        for kind in (events.MP_STORE_END, events.MP_RETRIEVE_END):
            bus.subscribe(kind, log_transfer_end)
        bus.subscribe(events.MP_LOOKUP_PREFETCH_END, log_lookup)

    def log_transfer_end(event):
        append(output / 'transfer-completions.jsonl', dict(ns=time.monotonic_ns(), event_wall_s=event.timestamp,
               request_id=event.session_id, event=event.event_type.name, **event.metadata))

    def log_lookup(event):
        append(output / 'lookup-completions.jsonl', dict(ns=time.monotonic_ns(), request_id=event.session_id,
               **event.metadata))

    def stage_ids(cache_context, block_ids):
        gpu_ids = original_stage(cache_context, block_ids)
        # The native stager keeps its downsampled lists here after staging them.
        staged.ids = id(gpu_ids), tuple(tuple(group) for group in block_ids)
        return gpu_ids

    def observed_copy(cache_context, block_ids_gpu, memory_objs, object_group_id, batch_size,
                      skip_first_n_tokens, direction, *, transfer_key):
        staged_id, cpu_ids = staged.ids
        assert staged_id == id(block_ids_gpu)
        original_copy(cache_context, block_ids_gpu, memory_objs, object_group_id, batch_size,
                      skip_first_n_tokens, direction, transfer_key=transfer_key)
        object_group = cache_context.kv_layer_groups_manager.object_groups[object_group_id]
        layout = cache_context.report_status()['kernel_groups']
        groups = []
        for index in object_group.kernel_group_indices:
            group = layout[index]
            groups.append(dict(id=index, layers=group['num_layers'], logical_block=group['tokens_per_block'],
                               engine_group=group['engine_group_idx'], slots_per_block=group['slots_per_block'],
                               block_ids=cpu_ids[index]))
        append(output / 'group-transfers.jsonl', dict(
            transfer_key=transfer_key, request_id=transfer_key.rsplit('#', 1)[0],
            direction=direction.name, device=cache_context.device.index, object_group=object_group_id,
            enqueued_ns=time.monotonic_ns(), groups=groups, skip=skip_first_n_tokens,
            host_bytes=sum(obj.get_size() for obj in memory_objs if obj is not None),
            object_mask=[obj is not None for obj in memory_objs]))

    storage_manager.__init__ = init_with_observer
    transfer.downsample_and_stage_block_ids = stage_ids
    transfer.transfer_kv_per_object_group = observed_copy


def main():
    from lmcache.v1.distributed.storage_manager import StorageManager
    from lmcache.v1.mp_observability.event import EventType
    from lmcache.v1.multiprocess.modules import lmcache_driven_transfer
    from lmcache.v1.platform.cuda.ipc_wrapper import set_vmm_fd_resolver
    from v4_sleep_transport import fd_receiver

    instrument(Path('/output'), StorageManager, EventType, lmcache_driven_transfer)
    with fd_receiver(os.environ['V11_B2_LMCACHE_FD_SOCKET']) as resolver:
        set_vmm_fd_resolver(resolver)
        try:
            runpy.run_module('lmcache.v1.multiprocess.http_server', run_name='__main__')
        finally:
            set_vmm_fd_resolver(None)


if __name__ == '__main__':
    main()
