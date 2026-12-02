"""B2 route switch across independently versioned TP8 P/D model pairs."""
import json
import os
from pathlib import Path
import time

from pd_router import fence_router, read_model_route
from phase1c_transition import ROLES, STAGES, check_receipt, run_stages


def initialize_route(lock_path):
    with Path(lock_path).open('x') as lock:
        lock.write('- 0\n')


def activate(lock_path, receipt_dir, target, ids_by_model, model_epochs, endpoint, launch,
             deadline_ns, *, after_sleep=None):
    """Switch a model pair under one admission fence and retain both raw stage receipts.

    launch(model, remaining_s) returns P/D started envelopes after both endpoints pass readiness.
    endpoint(model, role, action, epoch, options, timeout_s) calls the existing private worker control.
    model_epochs retains each pair's current or pending NIXL epoch for this round.
    """
    ids = [value for pair in ids_by_model.values() for value in pair.values()]
    if (set(ids_by_model) - {'K', 'G', 'D'} or target not in ids_by_model
            or any(set(pair) != set(ROLES) for pair in ids_by_model.values())
            or any(not isinstance(value, str) or not value for value in ids)
            or len(set(ids)) != len(ids)
            or set(model_epochs) - set(ids_by_model)
            or any(type(e) is not int or e < 0 for e in model_epochs.values())):
        raise ValueError('invalid model-pair identities or epochs')

    def remaining():
        seconds = (deadline_ns - time.monotonic_ns()) / 1e9
        if seconds <= 0:
            raise TimeoutError('B2 activation deadline')
        return seconds

    def stages(model, epoch, selected, folder):
        return run_stages(receipt_dir / folder,
                          lambda *args: endpoint(model, *args),
                          ids_by_model[model], epoch, deadline_ns, selected)

    started = time.monotonic_ns()
    receipt_dir = Path(receipt_dir)
    receipt_dir.mkdir(exist_ok=False)
    with fence_router(Path(lock_path), deadline_ns) as lock:
        previous, old_epoch = read_model_route(lock.read(64))
        if (previous == '-' and model_epochs
                or previous != '-' and model_epochs.get(previous) != old_epoch):
            raise ValueError('router and worker epoch ledger differ')
        drained = time.monotonic_ns()
        blocked_wait_ns = 0
        if previous != '-':
            pending = old_epoch + 1
            stages(previous, pending, STAGES[:2], 'old')
            model_epochs[previous] = pending
            if after_sleep is not None:
                # 只有这个钩子确实阻塞下个模型启动时，它的时间才可从墙钟扣除。
                wait_started_ns = time.monotonic_ns()
                after_sleep(previous, remaining())
                blocked_wait_ns = time.monotonic_ns() - wait_started_ns
        target_begin_ns = time.monotonic_ns()
        if target in model_epochs:
            mode = 'wake_checkpoint_same_worker'
            epoch = model_epochs[target]
            stages(target, epoch, STAGES[2:], 'target')
        else:
            mode = 'load_safetensors_cold'
            epoch = 0
            raw = launch(target, remaining())
            with (receipt_dir / 'target-start.json').open('x') as stream:
                json.dump(raw, stream, sort_keys=True)
            if set(raw) != set(ROLES):
                raise ValueError('cold launch requires both P and D readiness receipts')
            for role in ROLES:
                check_receipt(raw[role], role, ids_by_model[target], 'started', epoch)
        model_epochs[target] = epoch
        remaining()
        lock.seek(0)
        lock.write(f'{target} {epoch}\n'.encode())
        lock.truncate()
        lock.flush()
        os.fsync(lock.fileno())
        summary = dict(previous=None if previous == '-' else previous, target=target,
                       mode=mode, epoch=epoch, dispatch_ns=started, router_drained_ns=drained,
                       release_wait_ns=blocked_wait_ns, target_begin_ns=target_begin_ns,
                       route_ready_ns=time.monotonic_ns())
        with (receipt_dir / 'activation.json').open('x') as stream:
            json.dump(summary, stream, sort_keys=True)
    return summary


def activate_store(lock_path, receipt_dir, target, ids_by_model, launch, stop, deadline_ns,
                   *, after_stop=None, cold_first=True):
    """Stop the previous pair before Store starts the new P/D pair."""
    if target not in ids_by_model or set(ids_by_model[target]) != set(ROLES):
        raise ValueError('target must identify a P/D pair')
    started = time.monotonic_ns()

    def remaining():
        seconds = (deadline_ns - time.monotonic_ns()) / 1e9
        if seconds <= 0:
            raise TimeoutError('B1 activation deadline')
        return seconds

    out = Path(receipt_dir)
    out.mkdir(exist_ok=False)
    with fence_router(Path(lock_path), deadline_ns) as lock:
        previous, old_epoch = read_model_route(lock.read(64))
        if old_epoch != 0:
            raise ValueError('B1 route must describe a newly started pair')
        drained = time.monotonic_ns()
        wait_ns = 0
        if previous != '-':
            raw = stop(previous, remaining())
            with (out/'old-stop.json').open('x') as stream:
                json.dump(raw, stream, sort_keys=True)
            if previous not in ids_by_model or set(raw) != set(ROLES):
                raise ValueError('Store switch requires both old worker exit receipts')
            for role in ROLES:
                ack = check_receipt(raw[role], role, ids_by_model[previous], 'stopped', 0)
                if ack.get('exit_code') != 0 or ack.get('gone') is not True:
                    raise ValueError('old B1 container did not exit and release')
            if after_stop is not None:
                # 仅扣除确实阻塞新模型启动的释放门禁。
                wait_started = time.monotonic_ns()
                after_stop(previous, remaining())
                wait_ns = time.monotonic_ns()-wait_started
        mode = 'load_safetensors_cold' if previous == '-' and cold_first else 'start_store_new_worker'
        target_at = time.monotonic_ns()
        raw = launch(target, mode, remaining())
        with (out/'target-start.json').open('x') as stream:
            json.dump(raw,stream,sort_keys=True)
        if set(raw) != set(ROLES):
            raise ValueError('Store switch requires both new worker readiness receipts')
        for role in ROLES:
            check_receipt(raw[role], role, ids_by_model[target], 'started', 0)
        remaining()
        lock.seek(0)
        lock.write(f'{target} 0\n'.encode())
        lock.truncate()
        lock.flush()
        os.fsync(lock.fileno())
        result = dict(previous=None if previous == '-' else previous, target=target, mode=mode, epoch=0,
                      dispatch_ns=started, router_drained_ns=drained, release_wait_ns=wait_ns,
                      target_begin_ns=target_at, route_ready_ns=time.monotonic_ns())
        with (out/'activation.json').open('x') as stream:
            json.dump(result, stream, sort_keys=True)
    return result


def switch_metrics(activation, probe):
    """Primary intervals use the P controller clock, including the HTTP response."""
    dispatch = activation['dispatch_ns']
    ready = activation['route_ready_ns']
    send = probe['request_monotonic_ns']
    response = probe['response_monotonic_ns']
    wait = activation['release_wait_ns']
    if not 0 < dispatch <= ready <= send <= response:
        raise ValueError('switch, router and request clocks are out of order')
    if not 0 <= wait <= activation['target_begin_ns'] - activation['router_drained_ns']:
        raise ValueError('invalid blocking release wait window')
    return dict(total_s=(response-dispatch)/1e9, net_s=(response-dispatch-wait)/1e9,
                release_wait_s=wait/1e9, route_ready_s=(ready-dispatch)/1e9,
                serve_to_correct_response_s=(response-ready)/1e9,
                request_s=(response-send)/1e9)
