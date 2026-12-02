"""TP8/PP1 GLM-5.3 NIXL worker rebind for the frozen vLLM 0.30.0 runtime."""

from collections import Counter
import hashlib
import json
import os
from pathlib import Path


PP0_TP8 = {(0, rank) for rank in range(8)}
LAYERS = {"SPARSE": 78, "INDEXER": 21}
WORKER_QUEUES = (
    "_recving_metadata", "_recving_transfers", "_pd_glm53_read_audit", "_reqs_to_send", "_reqs_to_process",
    "_recv_failures", "_pending_recv_notifs", "_replicated_pcp_done_sending",
    "_handshake_futures", "consumer_notification_counts_by_req", "expected_consumer_notifications_by_req",
)
SCHEDULER_QUEUES = (
    "_reqs_need_recv", "_reqs_need_save", "_reqs_need_send", "_reqs_in_batch",
    "_reqs_not_processed", "_heartbeat_by_engine", "_heartbeat_req_engine",
)


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def pp0_payloads(records):
    require(len(records) == 8 and all(isinstance(row, dict) and len(row) == 1 for row in records),
            "Expected eight native (PP, TP) handshake mappings")
    payloads = {}
    for record in records:
        (key, payload), = record.items()
        require(type(key) is tuple and len(key) == 2 and all(type(rank) is int for rank in key)
                and key in PP0_TP8 and key not in payloads, "Expected unique PP0 × TP8 handshake keys")
        require(bool(payload.agent_metadata_bytes) and bool(payload.compatibility_hash),
                "Native NIXL handshake payload is empty")
        payloads[key] = payload
    hashes = {key[1]: hashlib.sha256(payload.agent_metadata_bytes).hexdigest() for key, payload in payloads.items()}
    require(len(set(hashes.values())) == 8 and len({payload.compatibility_hash for payload in payloads.values()}) == 1,
            "NIXL TP8 payloads are duplicated or incompatible")
    return payloads, hashes


def scheduler_quiet(scheduler):
    counts = {name: len(getattr(scheduler, name)) for name in SCHEDULER_QUEUES}
    require(not any(counts.values()) and not scheduler.has_pending_push_work(),
            f"NIXL scheduler still owns requests, leases or transfers: {counts}")
    return counts


def worker_quiet(worker):
    with worker._handshake_lock:
        counts = {name: len(getattr(worker, name)) for name in WORKER_QUEUES}
        counts.update({name: getattr(worker, name).qsize()
                       for name in ("_ready_requests", "_invalid_block_ids", "_failed_recv_reqs")})
    require(not any(counts.values()), f"NIXL worker still owns request, notification or handshake state: {counts}")
    return counts


def mapped_views(views):
    from vllm.device_allocator.cumem import CuMemAllocator

    allocations = {ptr: entry for ptr, entry in CuMemAllocator.get_instance().pointer_to_data.items()
                   if entry.tag == "kv_cache"}
    owners = set()
    for name, tensor in views.items():
        address = tensor.data_ptr()
        shape, stride = tuple(tensor.shape), tuple(tensor.stride())
        require(tensor.device.type == "cuda" and tensor.numel() > 0 and all(s >= 0 for s in stride),
                f"Unsupported GLM-5.3 NIXL view: {name}")
        end = address + (1 + sum((n-1)*s for n, s in zip(shape, stride))) * tensor.element_size()
        owner, = (ptr for ptr, entry in allocations.items()
                  if ptr <= address and end <= ptr + entry.handle[1] and not entry.is_asleep)
        owners.add(owner)
    require(bool(owners), "GLM-5.3 NIXL views have no active CuMem allocation")
    return len(owners)


def signature(views):
    return hashlib.sha256(json.dumps([
        (name, view.data_ptr(), list(view.shape), list(view.stride()), str(view.dtype), str(view.device))
        for name, view in sorted(views.items())
    ]).encode()).hexdigest()


def registered_geometry(worker):
    config = worker.kv_cache_config
    group, = config.transfer_groups
    specs = group.kv_cache_spec.kv_cache_specs
    regions = worker.region_names
    kinds = Counter(specs[name].cache_role.name for name in regions)
    require(config.transfer_group_ids == (0,) and group.kv_cache_spec.block_size == 64
            and kinds == LAYERS and len(set(regions)) == 99
            and set(worker.region_group_ids) == {0} and len(worker.region_group_ids) == 99,
            f"Unexpected GLM-5.3 region registration: {kinds}")
    require(len(worker.region_num_blocks) == len(worker.block_len_per_layer)
            == len(worker.block_stride_per_layer) == len(regions), "Incomplete NIXL region geometry")
    return dict(layers=dict(kinds), names=list(regions), block_size=worker.block_size,
                num_blocks=worker.num_blocks, region_num_blocks=list(worker.region_num_blocks),
                region_bytes=list(worker.block_len_per_layer), region_strides=list(worker.block_stride_per_layer))


def read_descriptor_domains(descs, block_ids, counts, lengths, roles, by_region):
    """Validate the posted descriptor sequence against the registered layer regions."""
    require(len(roles) == len(counts) == len(lengths) == 99 and Counter(roles) == LAYERS,
            "GLM-5.3 READ has unexpected region layout")
    require(len(block_ids) == (99 if by_region else 1), "GLM-5.3 READ has wrong group layout")
    expected = []
    domains = {role: dict(regions=0, descriptors=0, bytes=0) for role in LAYERS}
    offset = 0
    for i, (capacity, length, role) in enumerate(zip(counts, lengths, roles, strict=True)):
        blocks = block_ids[i if by_region else 0]
        require(len(blocks) > 0 and len(set(blocks)) == len(blocks)
                and all(0 <= block < capacity for block in blocks)
                and length == {"SPARSE": 41984, "INDEXER": 8448}[role],
                f"GLM-5.3 READ region {i} has invalid blocks or page size")
        expected.extend(offset + block for block in blocks)
        domain = domains[role]
        domain["regions"] += 1
        domain["descriptors"] += len(blocks)
        domain["bytes"] += len(blocks) * length
        offset += capacity
    require(list(descs) == expected, "Actual GLM-5.3 READ descriptor IDs differ from the selected KV regions")
    return domains


def process_start():
    return Path("/proc/self/stat").read_text().rsplit(")", 1)[1].split()[19]


def payload_receipt(worker):
    payload = worker.xfer_handshake_metadata
    require(payload is not None and bool(payload.agent_metadata_bytes), "Missing NIXL metadata")
    return dict(compatibility_hash=payload.compatibility_hash,
                agent_metadata_sha256=hashlib.sha256(payload.agent_metadata_bytes).hexdigest())


def new_transport(old):
    from vllm.config import set_current_vllm_config
    from vllm.distributed.kv_transfer.kv_connector.v1.nixl.pull_worker import NixlPullConnectorWorker

    with set_current_vllm_config(old.vllm_config):
        return NixlPullConnectorWorker(old.vllm_config, old.engine_id, old.kv_cache_config)


class PDGLM53NixlWorkerExtension:
    def pd_nixl_worker_rebind(self, action, epoch):
        from vllm.distributed.kv_transfer import get_kv_transfer_group
        from vllm.distributed.kv_transfer.kv_connector.v1.nixl.connector import NixlPullConnector
        from vllm.distributed.parallel_state import get_pp_group

        outer = get_kv_transfer_group()
        children = getattr(outer, "sub_connectors", (outer,))
        require(not outer.has_connector_metadata() and not any(child.has_connector_metadata() for child in children),
                "Connector still has bound request metadata")
        connector, = (child for child in children if isinstance(child, NixlPullConnector))
        require(connector.connector_scheduler is None and get_pp_group().rank_in_group == 0,
                "Expected a GLM-5.3 PP0 pull worker")
        siblings = tuple(child for child in children if child is not connector)
        require(len(siblings) <= 1, "Unexpected GLM-5.3 connector composition")
        if action == "detach":
            return self._pd_glm53_detach(connector, siblings, epoch)
        if action == "attach":
            return self._pd_glm53_attach(connector, siblings, epoch)
        raise ValueError(action)

    def _pd_glm53_detach(self, connector, siblings, epoch):
        old = connector.connector_worker
        require(type(epoch) is int and epoch == getattr(self, "_pd_glm53_epoch", 0) + 1
                and not getattr(self, "_pd_glm53_pending", None), "Unexpected GLM-5.3 detach epoch")
        require(old is not None and old.world_size == 8 and old.transfer_tp_rank == old.tp_rank
                and old.tp_rank in range(8) and old.pcp_size == old.dcp_size == 1
                and old.vllm_config.parallel_config.pipeline_parallel_size == 1
                and old.use_mla and not old._has_mamba and old.kv_buffer_device == "cuda"
                and not old.use_host_buffer and old.engine_id == connector.engine_id,
                "Unsupported GLM-5.3 NIXL runtime")
        pending = worker_quiet(old)
        geometry = registered_geometry(old)
        views = dict(old.device_kv_caches)
        require(set(views) == set(geometry["names"]), "NIXL views differ from the registered MLA/indexer regions")
        receipt = dict(epoch=epoch, pp_rank=0, rank=old.tp_rank, worker_pid=os.getpid(),
                       process_start=process_start(), engine_id=old.engine_id, geometry=geometry,
                       mapped_allocations=mapped_views(views), view_sha256=signature(views),
                       sibling_objects=[id(child) for child in siblings])
        before = payload_receipt(old)
        self._pd_glm53_pending = state = dict(receipt=receipt, connector=connector, old=old,
                                               views=views, siblings=siblings, payload=before, failed=True)
        old._handshake_initiation_executor.shutdown(wait=True)
        worker_quiet(old)
        old._pd_glm53_strict_shutdown = True
        old.shutdown()
        require(not any(getattr(old, name) for name in (
            "_registered_descs", "src_xfer_handles_by_block_size", "src_xfer_handles_by_tp_ratio",
            "_dram_src_handles_by_tp_ratio", "_dram_src_handles_by_block_size", "dst_xfer_side_handles",
            "_remote_agents", "_engine_clock_offset", "device_kv_caches", "host_xfer_buffers",
        )), "Native NIXL shutdown left live handles, mappings or agents")
        # 唤醒会新建 UCX agent，先释放已解除注册的旧 agent。
        old.nixl_wrapper = None
        connector.connector_worker = None
        state["failed"] = False
        return dict(receipt, action="detach", pending=pending, old_metadata=before)

    def _pd_glm53_attach(self, connector, siblings, epoch):
        state = getattr(self, "_pd_glm53_pending", None)
        require(state is not None and not state["failed"] and type(epoch) is int
                and state["connector"] is connector and connector.connector_worker is None
                and len(siblings) == len(state["siblings"]) and all(
                    a is b for a, b in zip(siblings, state["siblings"])
                ), "GLM-5.3 attach has no matching completed detach")
        previous = state["receipt"]
        require(epoch == previous["epoch"] and os.getpid() == previous["worker_pid"]
                and process_start() == previous["process_start"], "GLM-5.3 attach changed the original Worker")
        state["failed"] = True
        views = state["views"]
        require(signature(views) == previous["view_sha256"]
                and mapped_views(views) == previous["mapped_allocations"], "GLM-5.3 remap changed the saved KV views")
        worker = new_transport(state["old"])
        try:
            worker._pd_glm53_epoch = epoch
            worker.register_kv_caches(views)
            current = payload_receipt(worker)
            require(current["compatibility_hash"] == state["payload"]["compatibility_hash"]
                    and current["agent_metadata_sha256"] != state["payload"]["agent_metadata_sha256"]
                    and registered_geometry(worker) == previous["geometry"]
                    and worker.tp_rank == previous["rank"] and worker.engine_id == previous["engine_id"],
                    "GLM-5.3 rebind changed rank/geometry or retained stale agent metadata")
            worker_quiet(worker)
        except Exception as error:
            try:
                worker.shutdown()
            except Exception as cleanup:
                error.add_note(f"New NIXL worker cleanup failed: {cleanup!r}")
            raise
        connector.connector_worker = worker
        self._pd_glm53_epoch = epoch
        self._pd_glm53_pending = None
        return dict(previous, action="attach", request_epoch=epoch, new_metadata=current)



class PP0HandshakePublication:
    """Keep the vLLM 0.30 two-frame reply and atomically rotate the PP-aware payloads."""

    def __init__(self):
        import threading

        self.lock = threading.Lock()
        self.epoch = 0
        self.encoded = {}
        self.used = set()

    def initial(self, encoded):
        with self.lock:
            require(self.epoch == 0 and not self.encoded, "NIXL epoch-zero publication already initialized")
            self.encoded = encoded
            self.used.update(encoded.values())

    def withdraw(self, epoch):
        with self.lock:
            require(type(epoch) is int and epoch == self.epoch and set(self.encoded) == PP0_TP8,
                    "Cannot withdraw an incomplete or stale GLM-5.3 publication")
            self.encoded = {}
            self.epoch += 1
            return self.epoch

    def publish(self, epoch, encoded):
        with self.lock:
            require(type(epoch) is int and epoch == self.epoch and epoch > 0 and not self.encoded
                    and set(encoded) == PP0_TP8 and len(set(encoded.values())) == 8
                    and not self.used.intersection(encoded.values()), "Invalid or stale GLM-5.3 rank publication")
            self.encoded = encoded
            self.used.update(encoded.values())

    def reply(self, message, send, get_meta_msg):
        import msgspec
        import time

        try:
            query = msgspec.msgpack.decode(message)
        except msgspec.DecodeError:
            query = None
        with self.lock:
            payload = b""
            if (isinstance(query, list) and len(query) in (3, 4) and query[0] == get_meta_msg
                    and all(type(value) is int and value >= 0 for value in query[1:])):
                pp_rank, tp_rank = query[1:3]
                epoch = query[3] if len(query) == 4 else 0
                if epoch == self.epoch:
                    payload = self.encoded.get((pp_rank, tp_rank), b"")
            send(payload, msgspec.msgpack.encode(time.perf_counter()))

