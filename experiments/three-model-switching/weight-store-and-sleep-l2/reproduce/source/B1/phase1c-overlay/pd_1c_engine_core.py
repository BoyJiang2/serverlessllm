"""Kimi TP8 Step 1C transitions for the frozen vLLM 0.20.1 EngineCoreProc."""

import hashlib
import math
import time
from concurrent.futures import Future


RANKS = set(range(8))


def require(value, message):
    if not value:
        raise RuntimeError(message)


def nixl_scheduler(core, role):
    from vllm.distributed.kv_transfer.kv_connector.v1.nixl.connector import NixlConnector

    outer = core.scheduler.get_kv_connector()
    children = getattr(outer, '_connectors', (outer,))
    require(len(children) == (2 if role == 'P' else 1), 'Unexpected PD connector composition')
    child, = (connector for connector in children if isinstance(connector, NixlConnector))
    require(child.connector_scheduler is not None and child.connector_worker is None,
            'Expected the EngineCore-side NIXL connector')
    return child.connector_scheduler


def drained(core, nixl):
    scheduler = core.scheduler
    counts = {name: len(getattr(scheduler, name)) for name in (
        'requests', 'running', 'waiting', 'skipped_waiting', 'finished_req_ids',
    )}
    for name in ('_reqs_need_recv', '_reqs_need_save', '_reqs_need_send',
                 '_reqs_in_batch', '_reqs_not_processed'):
        counts['nixl.'+name] = len(getattr(nixl, name))
    require(core.is_scheduler_paused() and not core.has_work() and not any(counts.values()),
            f'PD scheduler is not drained or fenced: {counts}')
    return counts


def rank_rpc(core, method, timeout, *args):
    rows = core.collective_rpc(method, timeout=timeout, args=args)
    require(len(rows) == 8 and {row['rank'] for row in rows} == RANKS,
            f'{method} requires one receipt from each TP rank')
    return {row['rank']: row for row in rows}


def lmcache(core, timeout, operation):
    rows = rank_rpc(core, 'sllm_sleep_kv_rebind', timeout, operation)
    keys = ('pid', 'process_start', 'instance_id', 'view_signature', 'groups', 'bound',
            'asleep', 'export_ids', 'pending_stores', 'pending_retrieves')
    compact = {r: {k: row[k] for k in keys} for r, row in rows.items()}
    bound, asleep = operation in ('drain', 'register'), operation == 'asleep'
    require(all(row['bound'] is bound and row['asleep'] is asleep
                and not row['pending_stores'] and not row['pending_retrieves']
                for row in compact.values()), f'Unexpected Kimi LMCache {operation} state')
    return compact


def same_lmcache(before, after):
    keys = ('pid', 'process_start', 'instance_id', 'view_signature', 'groups')
    require(all(before[r][k] == after[r][k] for r in RANKS for k in keys),
            'LMCache worker, layout or instance changed')


def receipt(state, stage, started, **fields):
    state['stage'] = stage
    return dict(stage=stage, role=state['role'], epoch=state['epoch'], engine_id=state['engine_id'],
                peer_engine_id=state['peer_id'], started_ns=started, finished_ns=time.monotonic_ns(), **fields)


def fence(core, epoch, options, started):
    role = options['role']
    peer_id = options['peer_engine_id']
    require(role in ('P', 'D') and type(peer_id) is str and bool(peer_id), 'Missing PD role or peer')
    previous = getattr(core, '_pd_1c_state', None)
    require((previous is None or previous['stage'] == 'resumed') and not core.is_scheduler_paused()
            and not core.model_executor.is_sleeping, 'EngineCore already has a fence or PD transition')
    nixl = nixl_scheduler(core, role)
    require(peer_id != nixl.engine_id and epoch == nixl._handshake_epoch + 1
            and len(nixl._handshake_data) == 8, 'Expected an active TP8 publication at the previous epoch')
    state = dict(stage='fencing', epoch=epoch, role=role, peer_id=peer_id, engine_id=nixl.engine_id, nixl=nixl)
    core._pd_1c_state = state

    def finish():
        counts = drained(core, nixl)
        require(core.pause_scheduler(mode='keep', clear_cache=False) is None,
                'PD scheduler has additional work after drain')
        return receipt(state, 'fenced', started, pending=counts, scheduler_paused=True)

    try:
        pending = core.pause_scheduler(mode='wait', clear_cache=False)
        if pending is None:
            return finish()
    except Exception:
        state['stage'] = 'failed'
        raise
    response = Future()

    def complete(waited):
        try:
            waited.result()
            ack = finish()
        except Exception as error:
            state['stage'] = 'failed'
            response.set_exception(error)
        else:
            response.set_result(ack)

    pending.add_done_callback(complete)
    return response


def sleep(core, state, timeout, started):
    executor, nixl = core.model_executor, state['nixl']
    require(core.reset_prefix_cache(reset_running_requests=False, reset_connector=False),
            'Local GPU prefix cache did not reset')
    core.reset_mm_cache()
    core.reset_encoder_cache()
    if state['role'] == 'P':
        state['lmcache_before'] = lmcache(core, timeout, 'drain')
    next_epoch = nixl.withdraw_xfer_handshake_metadata(epoch=state['epoch']-1)
    require(next_epoch == state['epoch'], 'NIXL withdrawal returned another epoch')
    old = rank_rpc(core, 'pd_nixl_worker_rebind', timeout, 'detach', next_epoch)
    require(all(row['action'] == 'detach' and row['epoch'] == next_epoch
                and row['engine_id'] == state['engine_id'] and not any(row['pending'].values())
                for row in old.values()) and len({row['worker_pid'] for row in old.values()}) == 8,
            'NIXL detach receipts do not match this TP8 publication')
    state['old'] = old
    if state['role'] == 'P':
        require(all(old[r]['worker_pid'] == state['lmcache_before'][r]['pid'] for r in RANKS),
                'LMCache and NIXL did not run on the same original Workers')
        same_lmcache(state['lmcache_before'], lmcache(core, timeout, 'unregister'))
    require(not executor.is_sleeping, 'Executor entered Sleep before NIXL withdrawal')
    sleep_begin_ns = time.monotonic_ns()
    executor.sleep(level=2)
    sleep_end_ns = time.monotonic_ns()
    require(executor.is_sleeping and executor.sleeping_tags == {'weights', 'kv_cache'},
            'Executor did not reach native Sleep L2')
    sleeping_lm = None
    if state['role'] == 'P':
        sleeping_lm = lmcache(core, timeout, 'asleep')
        same_lmcache(state['lmcache_before'], sleeping_lm)
    return receipt(state, 'sleeping', started, sleep_begin_ns=sleep_begin_ns,
                   sleep_end_ns=sleep_end_ns, nixl=old, lmcache=sleeping_lm)


def restore(core, state, timeout, started):
    executor = core.model_executor
    require(executor.is_sleeping and executor.sleeping_tags == {'weights', 'kv_cache'},
            'Restore requires native Sleep L2')
    weight_map_ns = time.monotonic_ns()
    executor.wake_up(['weights'])
    reload_begin_ns = time.monotonic_ns()
    require(executor.is_sleeping and executor.sleeping_tags == {'kv_cache'},
            'Partial weight wake changed KV residency')
    reloaded = core.collective_rpc('reload_weights', timeout=timeout, kwargs=dict(is_checkpoint_format=True))
    require(len(reloaded) == 8 and all(item is None for item in reloaded),
            'Checkpoint reload did not return the native TP8 acknowledgments')
    kv_map_ns = time.monotonic_ns()
    executor.wake_up(['kv_cache'])
    kv_ready_ns = time.monotonic_ns()
    require(not executor.is_sleeping and not executor.sleeping_tags and core.is_scheduler_paused(),
            'Executor waking changed the scheduler fence or left memory asleep')

    rows = rank_rpc(core, 'pd_nixl_worker_rebind', timeout, 'attach', state['epoch'])
    for rank, row in rows.items():
        old = state['old'][rank]
        require(row['action'] == 'attach' and row['epoch'] == row['request_epoch'] == state['epoch']
                and all(row[k] == old[k] for k in ('engine_id', 'worker_pid', 'view_sha256', 'sibling_objects'))
                and row['new_metadata']['agent_metadata_sha256'] != old['old_metadata']['agent_metadata_sha256'],
                f'NIXL attach did not preserve original rank {rank} or did not rotate its agent')

    records = core.collective_rpc('get_kv_connector_handshake_metadata', timeout=timeout)
    require(len(records) == 8 and all(isinstance(row, dict) and len(row) == 1 for row in records),
            'Native handshake getter did not return eight rank records')
    payloads = {rank: payload for row in records for rank, payload in row.items()}
    require(set(payloads) == RANKS, 'Native handshake metadata omitted a rank')
    hashes = {}
    compatibility_hashes = {payload.compatibility_hash for payload in payloads.values()}
    require(len(compatibility_hashes) == 1, 'TP ranks disagree on NIXL compatibility')
    compatibility_hash, = compatibility_hashes
    for rank, payload in payloads.items():
        digest = hashlib.sha256(payload.agent_metadata_bytes).hexdigest()
        require(digest == rows[rank]['new_metadata']['agent_metadata_sha256']
                and payload.compatibility_hash == rows[rank]['new_metadata']['compatibility_hash'],
                f'Native handshake metadata differs from attach receipt on rank {rank}')
        hashes[rank] = digest
    require(len(set(hashes.values())) == 8, 'New rank payloads are duplicated')
    awake_lm = None
    if state['role'] == 'P':
        awake_lm = lmcache(core, timeout, 'register')
        same_lmcache(state['lmcache_before'], awake_lm)
    state.update(payloads=payloads, payload_hashes=hashes, compatibility_hash=compatibility_hash)
    compact = {r: {k: v for k, v in row.items() if k != 'agent_metadata_hex'} for r, row in rows.items()}
    return receipt(state, 'ready', started, scheduler_paused=True, weight_map_ns=weight_map_ns,
                   reload_begin_ns=reload_begin_ns, kv_map_ns=kv_map_ns, kv_ready_ns=kv_ready_ns,
                   nixl=compact, lmcache=awake_lm)


def transition(core, action, epoch, options=None):
    """Issue one private EngineCore utility operation after controller admission."""
    require(type(epoch) is int and epoch > 0, 'Expected a positive PD epoch')
    started = time.monotonic_ns()
    options = {} if options is None else options
    if action == 'fence':
        return fence(core, epoch, options, started)
    expected = {'sleep': 'fenced', 'restore': 'sleeping', 'publish': 'ready', 'resume': 'published'}[action]
    state = getattr(core, '_pd_1c_state', None)
    require(state is not None and state['epoch'] == epoch and state['stage'] == expected,
            f'PD {action} requires stage {expected} at epoch {epoch}')
    timeout = options.get('timeout_s')
    require(timeout is None or (type(timeout) in (int, float) and 0 < timeout < math.inf),
            'Invalid worker RPC timeout')
    state['stage'] = 'failed'
    drained(core, state['nixl'])
    if action == 'sleep':
        return sleep(core, state, timeout, started)
    if action == 'restore':
        return restore(core, state, timeout, started)
    if action == 'publish':
        require(not core.model_executor.is_sleeping, 'Cannot publish while executor is asleep')
        state['nixl'].publish_xfer_handshake_metadata(state.pop('payloads'), epoch=epoch)
        return receipt(state, 'published', started, scheduler_paused=True,
                       payload_hashes=state['payload_hashes'], compatibility_hash=state['compatibility_hash'])
    peer = options.get('peer_publication', {})
    digests = peer.get('payload_hashes', {})
    require(peer.get('stage') == 'published' and type(peer.get('epoch')) is int and peer['epoch'] == epoch
            and peer.get('role') == ('D' if state['role'] == 'P' else 'P')
            and peer.get('engine_id') == state['peer_id'] and peer.get('peer_engine_id') == state['engine_id']
            and peer.get('scheduler_paused') is True and peer.get('compatibility_hash') == state['compatibility_hash']
            and set(map(str, digests)) == set(map(str, RANKS))
            and len(set(digests.values())) == 8 and not core.model_executor.is_sleeping,
            'Missing matching fenced peer publication')
    core.resume_scheduler()
    require(not core.is_scheduler_paused(), 'Native resume did not clear scheduler pause')
    return receipt(state, 'resumed', started, scheduler_paused=False)

