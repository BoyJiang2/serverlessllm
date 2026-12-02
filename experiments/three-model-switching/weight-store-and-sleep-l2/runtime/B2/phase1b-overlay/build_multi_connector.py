"""Generate the upstream #46865 MultiConnector backport for the frozen 0.20.1 image."""

import argparse
import ast
import hashlib
import logging
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch


NIXL_SCHEDULER_SHA = 'dae4308c3545aeedcedbff6a6dfb15b9d7429b0995b88e4a5fc9c7bcca65b319'
ORIGINAL_SHA = 'bd7e831f37fed04965d2ba3d0a7bd0cecb662b960833823f4f884f202e4c9fb4'
LMCACHE_SHA = {
    '0.5.5-v11-hma': 'afa0665fe589b1c7561be3b5b37eea304a1501712aadfa6c6f9e6ddf5b1c8708',
    '0.5.6-v11-hma': '2f7d757d2073fc944ffac2d2c794f727623297fd69215741d423120fb724f986',
}
EMPTY = b'        empty_blocks = blocks.new_empty()\n'
OLD = (b'                # Call with empty blocks for other connectors.\n'
       b'                c.update_state_after_alloc(request, empty_blocks, 0)\n')
NEW = (b'                # Other connectors still receive the request\'s real blocks.\n'
       b'                c.update_state_after_alloc(request, blocks, 0)\n')


def sha(content):
    return hashlib.sha256(content).hexdigest()


def method(source, owner, name, namespace=None):
    owner_node, = (node for node in ast.parse(source).body
                   if isinstance(node, ast.ClassDef) and node.name == owner)
    function, = (node for node in owner_node.body
                 if isinstance(node, ast.FunctionDef) and node.name == name)
    tree = ast.Module(body=[ast.parse('from __future__ import annotations').body[0], function],
                      type_ignores=[])
    env = {} if namespace is None else namespace.copy()
    exec(compile(tree, f'<{owner}.{name}>', 'exec'), env)
    return env[name]


def render(original):
    if sha(original) != ORIGINAL_SHA:
        raise ValueError(f'Unexpected frozen MultiConnector source {sha(original)}')
    if original.count(EMPTY) != 1 or original.count(OLD) != 1:
        raise ValueError('Unexpected MultiConnector allocation implementation')
    patched = original.replace(EMPTY, b'').replace(OLD, NEW)
    compile(patched, 'multi_connector.py', 'exec')
    return patched


class Blocks:
    def __init__(self, block_ids):
        self.block_ids = block_ids

    def new_empty(self):
        return Blocks(())

    def get_block_ids(self):
        return self.block_ids


def matrix_test(original, patched):
    request = SimpleNamespace(request_id='cpu-probe')
    blocks = Blocks(([13, 21], [31]))
    lookup = method(patched, 'MultiConnector', 'get_num_new_matched_tokens')
    former = method(original, 'MultiConnector', 'update_state_after_alloc')
    updated = method(patched, 'MultiConnector', 'update_state_after_alloc')
    for hits, expected in (((0, 0), (0, 0)), ((512, 256), (512, 0)), ((0, 512), (0, 512))):
        calls = [[], []]
        connectors = []
        for i, hit in enumerate(hits):
            connectors.append(SimpleNamespace(
                get_num_new_matched_tokens=lambda _r, _n, value=hit: (value, bool(value)),
                update_state_after_alloc=lambda r, b, n, slot=i: calls[slot].append((r, b, n)),
            ))
        state = SimpleNamespace(_requests_to_connector={}, _connectors=connectors)
        chosen, async_load = lookup(state, request, 0)
        assert (chosen, async_load) == (sum(expected), bool(sum(expected)))
        former(state, request, blocks, chosen)
        assert [row[0][1] is blocks for row in calls] == [n > 0 for n in expected]
        for row in calls:
            row.clear()
        updated(state, request, blocks, chosen)
        assert calls == [[(request, blocks, n)] for n in expected]


def lmcache_test(source):
    class States:
        BYPASS_LMCACHE = 'bypass'
        PREFETCHING = 'prefetching'
        WAITING_FOR_LOAD = 'waiting'
        READY = 'ready'

    update = method(source, 'LMCacheMPConnector', 'update_state_after_alloc',
                    dict(LMCacheMPRequestState=States, logger=logging.getLogger(__name__)))
    request = SimpleNamespace(request_id='cpu-probe')
    blocks = Blocks(([13, 21],))
    for n, expected in ((0, States.READY), (512, States.WAITING_FOR_LOAD)):
        appended = []
        unlocked = []
        tracker = SimpleNamespace(state=States.PREFETCHING,
                                  num_allocated_blocks=lambda: {},
                                  needs_retrieve=lambda: True,
                                  append_block_ids=lambda groups, *_: appended.append(groups),
                                  num_lmcache_hit_tokens=512, num_vllm_hit_tokens=0,
                                  get_token_ids=lambda: [8] * 512, cache_salt='', request_configs=None)
        adapter = SimpleNamespace(cleanup_lookup_result=lambda _: None,
                                  free_lookup_locks=lambda **kwargs: unlocked.append(kwargs['end']))
        state = SimpleNamespace(_get_request_tracker=lambda _: tracker, scheduler_adapter=adapter,
                                _mamba_relocation_window=0)
        update(state, request, blocks, n)
        assert appended == [([13, 21],)] and tracker.state == expected
        assert unlocked == ([] if n else [512])



def pd_metadata_test(multi_source, nixl_source, lmcache_source):
    logger = logging.getLogger(__name__)
    lookup = method(nixl_source, 'NixlConnectorScheduler', 'get_num_new_matched_tokens',
                    dict(logger=logger))
    alloc = method(nixl_source, 'NixlConnectorScheduler', 'update_state_after_alloc',
                   dict(logger=logger))
    nixl_finished = method(nixl_source, 'NixlConnectorScheduler', 'request_finished',
                           dict(logger=logger, time=time,
                                envs=SimpleNamespace(VLLM_NIXL_ABORT_REQUEST_TIMEOUT=60)))
    lmcache_finished = method(lmcache_source, 'LMCacheMPConnector', 'request_finished')
    finish = method(multi_source, 'MultiConnector', 'request_finished')
    status = SimpleNamespace(FINISHED_LENGTH_CAPPED=1)
    nixl = SimpleNamespace(use_host_buffer=False, engine_id='P', side_channel_host='@@P_ADDRESS@@',
                          side_channel_port=48600,
                          vllm_config=SimpleNamespace(parallel_config=SimpleNamespace(tensor_parallel_size=8)),
                          _has_mamba=False, _reqs_in_batch=set(), _reqs_need_send={}, _reqs_need_recv={},
                          get_sw_clipped_blocks=lambda ids: ids)
    lm = SimpleNamespace(lazy_offload=False, _can_store=True,
                         _get_request_tracker=lambda _: SimpleNamespace(num_vllm_hit_tokens=0,
                                                                       num_lmcache_hit_tokens=512),
                         _cleanup_request_tracker=lambda _: None,
                         scheduler_adapter=SimpleNamespace(end_session=lambda _: None,
                                                           cleanup_lookup_result=lambda _: None))
    blocks = Blocks(([13, 21],))
    connectors = [
        SimpleNamespace(request_finished=lambda r, b: nixl_finished(nixl, r, (b,))),
        SimpleNamespace(request_finished=lambda r, b: lmcache_finished(lm, r, b)),
    ]
    multi = SimpleNamespace(_connectors=connectors, _extra_async_saves={}, _requests_to_connector={})
    p = SimpleNamespace(request_id='probe-prefill', status=1,
                        kv_transfer_params=dict(do_remote_prefill=False, do_remote_decode=True))
    assert lookup(nixl, p, 0) == (0, False)
    alloc(nixl, p, blocks, 0)
    assert p.request_id in nixl._reqs_in_batch and not nixl._reqs_need_recv
    with patch.dict(sys.modules, {'vllm.v1.request': SimpleNamespace(RequestStatus=status)}):
        delayed, output = finish(multi, p, blocks.block_ids[0])
        assert delayed and multi._extra_async_saves[p.request_id] == 1
        assert output['remote_block_ids'] == ([13, 21],)
        assert output['do_remote_prefill'] and not output['do_remote_decode']
        assert output['remote_engine_id'] == 'P' and output['remote_request_id'] == p.request_id
        assert p.request_id in nixl._reqs_need_send
        p.kv_transfer_params['cached_token_stats'] = True
        try:
            finish(multi, p, blocks.block_ids[0])
        except RuntimeError as error:
            assert 'Only one connector can produce KV transfer params' in str(error)
        else:
            raise AssertionError('Competing output metadata should be rejected')
    d = SimpleNamespace(request_id='probe-decode', kv_transfer_params=dict(output))
    alloc(nixl, d, blocks, 0)
    assert nixl._reqs_need_recv[d.request_id] == (d, ())


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument('--original', type=Path, required=True)
    cli.add_argument('--nixl-scheduler', type=Path, required=True)
    cli.add_argument('--lmcache', type=Path, action='append', required=True)
    cli.add_argument('--output', type=Path, required=True)
    args = cli.parse_args()
    original = args.original.read_bytes()
    patched = render(original)
    matrix_test(original, patched)
    nixl_source = args.nixl_scheduler.read_bytes()
    if sha(nixl_source) != NIXL_SCHEDULER_SHA:
        raise ValueError(f'Unexpected Nixl scheduler SHA {sha(nixl_source)}')
    for path in args.lmcache:
        content = path.read_bytes()
        if sha(content) not in LMCACHE_SHA.values():
            raise ValueError(f'Unexpected LMCache connector SHA {sha(content)}: {path}')
        lmcache_test(content)
        pd_metadata_test(patched, nixl_source, content)
    try:
        with args.output.open('xb') as stream:
            stream.write(patched)
    except FileExistsError:
        if args.output.read_bytes() != patched:
            raise
    print(f'PASS frozen source {sha(original)}')
    print(f'PASS cold / first-hit priority / second-hit with identical real blocks')
    print(f'PASS {len(args.lmcache)} frozen LMCache zero-external real-block contracts')
    print('PASS Nixl P-side handoff, D zero-token notification, async-send fan-in and duplicate metadata guard')
    print(f'PASS output {sha(patched)} {args.output}')


if __name__ == '__main__':
    main()

