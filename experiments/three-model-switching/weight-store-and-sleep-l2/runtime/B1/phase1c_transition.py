"""Coordinate the existing private 1C utilities across P and D."""
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import re
import time

from pd_router import commit_router_epoch, fence_router


ROLES = ('P', 'D')
STAGES = (
    ('fence', 'fenced'),
    ('sleep', 'sleeping'),
    ('restore', 'ready'),
    ('publish', 'published'),
    ('resume', 'resumed'),
)


def check_receipt(data, role, ids, expected, epoch):
    peer = 'D' if role == 'P' else 'P'
    ack = data.get('receipt')
    if (data.get('ok') is not True or not isinstance(ack, dict)
            or (ack['role'], ack['stage'], ack['epoch']) != (role, expected, epoch)
            or (ack['engine_id'], ack['peer_engine_id']) != (ids[role], ids[peer])
            or not 0 < ack['started_ns'] <= ack['finished_ns']):
        raise ValueError(f'{role} returned an unsuccessful or misbound {expected} receipt')
    if expected in ('fenced', 'ready', 'published', 'resumed'):
        if ack.get('scheduler_paused') is not (expected != 'resumed'):
            raise ValueError(f'{role} returned unexpected scheduler state at {expected}')
    if expected == 'published':
        payloads = ack['payload_hashes']
        if (set(payloads) != set(map(str, range(8))) or len(set(payloads.values())) != 8
                or any(not re.fullmatch('[a-f0-9]{64}', digest) for digest in payloads.values())
                or not ack.get('compatibility_hash')):
            raise ValueError(f'{role} publication has invalid rank metadata')
    return ack


def run_stages(receipt_dir, endpoint, ids, epoch, deadline_ns, stages, *, after_sleep=None):
    """Run a contiguous span of stages while the caller holds router admission closed."""
    if set(ids) != set(ROLES) or len(set(ids.values())) != 2 or type(epoch) is not int or epoch < 1:
        raise ValueError('two distinct PD engines and a positive epoch are required')
    out = Path(receipt_dir)
    out.mkdir(exist_ok=False)
    final = {}
    with ThreadPoolExecutor(max_workers=2) as pool:
        for action, stage in stages:
            remaining = (deadline_ns - time.monotonic_ns()) / 1e9
            if remaining <= 0:
                raise TimeoutError(f'deadline before {action}')
            futures = {}
            for role in ROLES:
                peer = 'D' if role == 'P' else 'P'
                options = {}
                if action == 'fence':
                    options.update(role=role, peer_engine_id=ids[peer])
                if action in ('sleep', 'restore'):
                    options['timeout_s'] = remaining
                if action == 'resume':
                    options['peer_publication'] = final['publish'][peer]
                futures[role] = pool.submit(endpoint, role, action, epoch, options, remaining)
            raw = {}
            for role, future in futures.items():
                try:
                    raw[role] = future.result(timeout=max(0, (deadline_ns - time.monotonic_ns()) / 1e9))
                except Exception as error:
                    raw[role] = dict(ok=False, error=f'{type(error).__name__}: {error}')
                with (out / f'{action}-{role}.json').open('x') as stream:
                    json.dump(raw[role], stream, sort_keys=True)
            receipts = {role: check_receipt(raw[role], role, ids, stage, epoch) for role in ROLES}
            if action == 'publish' and receipts['P']['compatibility_hash'] != receipts['D']['compatibility_hash']:
                raise ValueError('P/D NIXL compatibility hashes differ')
            final[action] = receipts
            if action == "sleep" and after_sleep is not None:
                after_sleep()
    return final


def transition(lock_path, receipt_dir, endpoint, ids, epoch, deadline_ns, *, after_sleep=None):
    """endpoint(role, action, epoch, options, timeout) returns the native envelope."""
    # 保持整个事务期间的业务闸门，任一节点失败都不能推进下一阶段。
    with fence_router(lock_path, deadline_ns) as lock:
        if int(lock.read(64)) != epoch - 1:
            raise ValueError('local route epoch differs from the engines')
        final = run_stages(receipt_dir, endpoint, ids, epoch, deadline_ns, STAGES,
                           after_sleep=after_sleep)
        if time.monotonic_ns() >= deadline_ns:
            raise TimeoutError('deadline before route epoch commit')
        commit_router_epoch(lock, epoch)
    return final
