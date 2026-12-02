"""Qualify a v6 Host KV request against the resident LMCache's native events."""
import hashlib
import json
from pathlib import Path
import re
import time

from phase1b_verify_lmcache import CHUNKS, FILES, RANKS, TOKENS, require, window

NAMES = {
    'K': '/mnt/raid/models/Kimi-K2.6',
    'G': '/mnt/raid/models/GLM-5.3',
    'D': '/mnt/raid/models/DeepSeek-V4-Pro',
}

# 来自固定镜像的 B1/B2 原始 LMCache 事件。五个值依次为引擎组、层数、逻辑块、
# 物理 slot 和 512 token 的实际 block ID 数。V4 的 window 并不覆盖整段前缀。
LAYOUT = {
    'K': ((0, 61, 16, 16, 32),),
    'G': ((0, 21, 64, 64, 8), (0, 78, 64, 64, 8)),
    'D': (
        (0, 31, 256, 2, 2), (0, 30, 256, 64, 2), (0, 30, 256, 64, 2),
        (1, 31, 64, 64, 4), (2, 30, 64, 64, 4), (3, 31, 8, 8, 32),
        (4, 30, 4, 4, 4), (4, 30, 4, 4, 4),
    ),
}
COPY_BYTES = {'K': 35_979_264, 'G': 27_617_280, 'D': 49_362_656}


class Incomplete(Exception):
    """The observer has not appended all expected events yet."""


def rows(path):
    if path.is_file():
        with path.open(encoding='utf-8') as stream:
            for line in stream:
                # 服务端正在写入最后一行时，下一次读取再纳入该条。
                if line.endswith('\n'):
                    yield json.loads(line)


def check_lookup(row, namespace, expect_hit):
    hit = TOKENS if expect_hit else 0
    require(row['model_name'] == namespace and row['cache_salt'] == ''
            and row['requested_tokens'] == TOKENS and row['hit_tokens'] == hit
            and row['l1_hit_tokens'] == hit and row['l2_hit_tokens'] == 0
            and row['found_count'] == (CHUNKS if expect_hit else 0)
            and not row['early_exit_reason'], 'unexpected LMCache lookup result')


def check_groups(groups, model, expect_hit):
    require(len(groups) == len(LAYOUT[model]), 'wrong number of physical Host KV groups')
    ids_by_engine_group = {}
    for group_id, (group, layout) in enumerate(zip(groups, LAYOUT[model], strict=True)):
        engine, layers, logical, slots, count = layout
        ids = group['block_ids']
        require((group['id'], group['engine_group'], group['layers'], group['logical_block'],
                 group['slots_per_block'], len(ids)) == (group_id, engine, layers, logical, slots, count),
                'unexpected logical/physical Host KV group geometry')
        # V4 滑窗组读取只回填最后一个 chunk，前一个 chunk 的空槽保留 0。
        pad = count // CHUNKS if model == 'D' and engine and expect_hit else 0
        nonzero = ids[pad:]
        require(all(type(x) is int and x == 0 for x in ids[:pad])
                and len(set(nonzero)) == len(nonzero)
                and all(type(x) is int and x > 0 for x in nonzero),
                'invalid block ID coverage for physical Host KV group')
        require(ids == ids_by_engine_group.setdefault(engine, ids),
                'physical groups disagree on previously validated engine block IDs')


def collect(pool, engine_request_id, start, end):
    result = {}
    for kind, (filename, clock) in FILES.items():
        selected = []
        for row in rows(pool / filename):
            inside = start <= row[clock] <= end
            if kind != 'commits':
                require(inside == (row['request_id'] == engine_request_id),
                        f'{filename}: foreign request during exact probe or mismatched clock')
            if inside:
                require(not row.get('error') and not row.get('failed'),
                        f'{filename}: failed event within exact probe')
                selected.append(row)
        result[kind] = selected
    return result


def check_request(events, model, engine_request_id, expect_hit, response_ns):
    ns = NAMES[model]
    lookups = events['lookup']
    require(len(lookups) <= 1, 'multiple lookups for an exact Host KV request')
    if not lookups:
        raise Incomplete('no Host KV lookup yet')
    lookup, = lookups
    require(lookup['ns'] <= response_ns, 'Host KV lookup follows the router response')
    check_lookup(lookup, ns, expect_hit)

    direction = 'H2D' if expect_hit else 'D2H'
    event = 'MP_RETRIEVE_END' if expect_hit else 'MP_STORE_END'
    devices = RANKS if expect_hit else {0}
    groups = {row['transfer_key']: row for row in events['groups']}
    copies = {row['transfer_key']: row for row in events['copies']}
    require(len(groups) == len(events['groups']) <= len(devices)
            and len(copies) == len(events['copies']) <= len(devices),
            'duplicate or excess transfer event')
    for row in groups.values():
        require(re.fullmatch(re.escape(engine_request_id) + r'#\d+', row['transfer_key'])
                and type(row['device']) is int and row['device'] in devices and row['direction'] == direction
                and row['object_group'] == 0 and row['skip'] == 0
                and row['object_mask'] == [True] * CHUNKS and row['host_bytes'] == COPY_BYTES[model],
                'invalid staged Host KV transfer')
        check_groups(row['groups'], model, expect_hit)
    for completion in copies.values():
        require(re.fullmatch(re.escape(engine_request_id) + r'#\d+', completion['transfer_key'])
                and completion['event'] == event and completion['model_name'] == ns
                and completion.get('cache_salt', '') == '' and completion['num_tokens'] == TOKENS
                and completion['device'] in {f'cuda:{d}' for d in devices}
                and completion['retrieved_count' if expect_hit else 'stored_count'] == CHUNKS
                and completion['total_bytes'] == COPY_BYTES[model]
                and type(completion['engine_id']) is int and completion['engine_id'] > 0,
                'invalid Host KV copy completion')
    require(len({g['device'] for g in groups.values()}) == len(groups)
            and len({c['device'] for c in copies.values()}) == len(copies)
            and len({c['engine_id'] for c in copies.values()}) == len(copies),
            'duplicate rank in Host KV transport')
    if len(groups) < len(devices) or len(copies) < len(devices):
        raise Incomplete('waiting for native Host KV transfer completion')
    require(set(groups) == set(copies), 'copy completion keys differ from the staged keys')
    for key, completion in copies.items():
        group = groups[key]
        require(completion['device'] == f"cuda:{group['device']}"
                and lookup['ns'] <= group['enqueued_ns'] <= completion['ns'],
                'mismatched device or ordering for the same transfer key')
        if expect_hit:
            require(completion['ns'] <= response_ns, 'Host KV retrieval completed after router response')

    commits = events['commits']
    keys = [key for row in commits for key in row['committed']]
    if expect_hit:
        require(not commits, 'warm request committed new Host KV objects')
    else:
        require(len(keys) <= CHUNKS, 'too many committed Host KV objects')
        for row in commits:
            require(next(iter(groups.values()))['enqueued_ns'] <= row['ns'],
                    'Host KV commit preceded the staged write')
        require(all(key['model_name'] == ns and key['object_group_id'] == 0 and key['cache_salt'] == ''
                    and re.fullmatch(r'[0-9a-f]{64}', key['chunk_hash_hex']) for key in keys),
                'committed Host KV keys belong to another prefix namespace')
        if len(keys) < CHUNKS:
            raise Incomplete('waiting for the two native Host KV commits')
        require(len({key['chunk_hash_hex'] for key in keys}) == CHUNKS
                and len({key['kv_rank'] for key in keys}) == 1,
                'expected distinct Host KV chunks committed by one MLA writer')
    return dict(namespace=ns, host_hit_tokens=lookup['l1_hit_tokens'], direction=direction,
                devices=sorted(devices), total_bytes=COPY_BYTES[model] * len(devices), events=events)


def qualify_host_kv(pool, model, probe, engine_request_id, expect_hit, deadline_ns):
    """Return exact native-event evidence for a successful routed 560-token probe."""
    require(model in NAMES and probe['model'] == model and type(expect_hit) is bool,
            'Host KV model or expected hit mode differs from the probe')
    pool = Path(pool)
    start, response = probe['request_monotonic_ns'], probe['response_monotonic_ns']
    window((probe['request_id'], engine_request_id, start, response))
    limit = min(deadline_ns, response + 90 * 10**9)
    last = None
    while (end := time.monotonic_ns()) < limit:
        events = collect(pool, engine_request_id, start, end)
        try:
            result = check_request(events, model, engine_request_id, expect_hit, response)
        except Incomplete as e:
            last = e
            time.sleep(min((limit-end)/1e9, 0.2))
        else:
            return dict(result, passed=True, request_id=probe['request_id'],
                        engine_request_id=engine_request_id, request_window_ns=[start, end],
                        response_monotonic_ns=response)
    raise TimeoutError(f'No complete Host KV evidence for {engine_request_id}: {last}')


def qualify_namespace(pool, receipt, namespace, tokens, expect_hit, started_ns, deadline_ns):
    """Bind a direct namespace probe to the exact server lookup event and input digest."""
    require(namespace in NAMES.values() and type(expect_hit) is bool and len(tokens) == TOKENS
            and all(type(t) is int and t >= 0 for t in tokens), 'invalid namespace lookup input')
    token_sha = hashlib.sha256(json.dumps(tokens, separators=(',', ':')).encode()).hexdigest()
    reqid = receipt['request_id']
    require(re.fullmatch(r'v11-b2-namespace-[0-9a-f]{32}', reqid)
            and receipt['namespace'] == namespace and receipt['token_sha256'] == token_sha
            and receipt['hit_tokens'] == (TOKENS if expect_hit else 0), 'namespace client receipt mismatch')
    limit = min(deadline_ns, time.monotonic_ns() + 20 * 10**9)
    while (end := time.monotonic_ns()) < limit:
        hits = [row for row in rows(Path(pool) / FILES['lookup'][0]) if row['request_id'] == reqid]
        if hits:
            native, = hits
            require(started_ns <= native['ns'] <= end, 'namespace event is outside its monotonic interval')
            check_lookup(native, namespace, expect_hit)
            return dict(receipt=receipt, server=native, started_ns=started_ns, finished_ns=end)
        time.sleep(min((limit-end)/1e9, 0.2))
    raise TimeoutError(f'No native namespace lookup event for {reqid}')


def cross_model_namespace(previous, active):
    """Prove the same committed prefix misses under the incoming model namespace."""
    old, new = previous['receipt'], active['receipt']
    require(old['namespace'] != new['namespace'] and old['request_id'] != new['request_id']
            and old['token_sha256'] == new['token_sha256'] and old['hit_tokens'] == TOKENS
            and new['hit_tokens'] == 0 and previous['finished_ns'] <= active['started_ns'],
            'old model prefix is not proven isolated from the incoming model')
    return dict(passed=True, previous=previous, active=active)
