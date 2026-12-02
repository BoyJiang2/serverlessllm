"""Exercise native EXT result gates with CPU fixtures and real dry-run commands."""
from copy import deepcopy
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from unittest.mock import patch

from tiers import SEQUENCE, tier


def reject(check, value, detail):
    try:
        check(value)
    except ValueError:
        return
    raise AssertionError(detail)


def results(baseline, run, sequence=SEQUENCE):
    if baseline == 'B1':
        from v7_b1_store_trace import store_paths
    pools = {'P': 'a'*64, 'D': 'b'*64}
    seen = set()
    rows = []
    for i, code in enumerate(sequence):
        revisit = code in seen
        store = baseline == 'B1' and i > 0
        action = ('start_store_new_worker' if store else
                  'wake_checkpoint_same_worker' if revisit else 'load_safetensors_cold')
        proof = dict(request_id=f'{run}-{i:02d}-{code}', native_request_id='fixture-native', response_id='fixture-response',
                     decode_read_ranks=list(range(8)), d_external_tokens=560, d_local_cache_tokens=0, d_computed_tokens=0,
                     rdma_bytes=1, host_hit_tokens=512 if revisit else 0, host_direction='H2D' if revisit else 'D2H',
                     host_copy_ranks=list(range(8)) if revisit else [0], host_bytes=1, p_local_cache_tokens=0,
                     cross_model_zero_hit=bool(i))
        row = dict(step=i, model=code, action=action, gold='exact', formal_evidence=proof)
        if baseline == 'B1':
            row['worker_containers'] = {role: f'{i*2+j+1:064x}' for j, role in enumerate(pools)}
            row['store'] = {role: None for role in pools}
            if store:
                n = len(store_paths(code))
                row['store'] = {role: dict(paths=n, hit_paths=0, missed_paths=n, hit_bytes=0, file_read_bytes=1,
                                          cache_state='full_miss', ranks=list(range(8)), raw_sha256='e'*64,
                                          worker_container_id=cid, pool_container_id=pools[role])
                                for role, cid in row['worker_containers'].items()}
            row['timing'] = dict(release_wait_s=0, net_s=1, total_s=1, old_gpu_release_gate_s=int(i > 0))
            row['release_attribution'] = dict(human_observation_s=0, necessary_recovery_observed_s=1,
                                              remaining_unattributed_s=0) if i else None
        rows.append(row)
        seen.add(code)
    return dict(run_id=run, baseline=baseline, protocol=f'v7-{baseline.lower()}', sequence='EXT',
                errors=[], expected_segments=len(sequence), segments=rows, host_kv_pool_container_id='c'*64,
                store_pool_container_ids=pools, memory=dict(passed=True, run_id=run, attribution_complete=True),
                release=dict(passed=True, run_id=run, handoff_eligible=True, common_zero_seconds=60.0))


def run_checks(runtime):
    sys.path.insert(0, str(runtime))
    from accept_extreme import check_extreme
    from phase1b_lmcache import check_pool_receipt
    from v6_sidecars import STORE_BLOCK_BYTES, wait_ready
    from v7_phase_a import verify_formal_b2_result

    lock = runtime/'extreme-config-lock.json'
    config = json.loads(lock.read_bytes())
    baseline = config['baseline']
    cold = config.get('cold_start_model')
    sequence = cold or SEQUENCE
    run = config['run_prefix']+'20261201T130000Z'
    if baseline == 'B1':
        from v7_phase_a import verify_formal_b1_result
        verify = verify_formal_b1_result
    else:
        verify = verify_formal_b2_result
    initial = results(baseline, run, sequence)
    assert verify(initial)['host_returns'] == (0 if cold else 4)
    probes = [('d_computed_tokens', 1, 0), ('rdma_bytes', 0, 0)]
    if not cold:
        probes.extend([('cross_model_zero_hit', False, 1), ('host_hit_tokens', 0, 3)])
    for field, value, step in probes:
        bad = deepcopy(initial)
        bad['segments'][step]['formal_evidence'][field] = value
        reject(verify, bad, f'result accepted corrupted {field}')
    bad = deepcopy(initial)
    bad['release']['common_zero_seconds'] = 59.99
    reject(verify, bad, 'result accepted a short release')

    gib = config['host_kv']['P']
    bytes_ = gib << 30
    shared = dict(pool_gib=gib, expected_bytes=bytes_, configured_bytes=bytes_, pool_ready=True,
                  pid=1, page_size=4096, started_ns=1, completed_ns=2)
    pinned = shared | dict(mode='cuda_pinned', pin_passed=True, same_buffer_resident_bytes=bytes_,
                           registered_ranges=[[0, bytes_]], registered_pinned_bytes=bytes_)
    fallback = shared | dict(mode='anonymous_fallback', pin_passed=False, same_buffer_resident_bytes=None,
                             anonymous_mapping_bytes=bytes_, registered_ranges=[], registered_pinned_bytes=0,
                             pin_failure=dict(operation='cudaHostRegister', offset_bytes=0, size_bytes=bytes_, outcome='failed'))
    assert check_pool_receipt(pinned, gib) == pinned
    assert check_pool_receipt(fallback, gib) == fallback
    reject(lambda r: check_pool_receipt(r, gib), fallback | {'anonymous_mapping_bytes': 0}, 'accepted partial fallback')
    reject(lambda r: check_pool_receipt(r, gib), pinned | {'registered_ranges': [[0, bytes_-4096]]}, 'accepted partial registration')

    from hashlib import sha256
    initial.update(extreme_tier=config, extreme_lock_sha256=sha256(lock.read_bytes()).hexdigest())
    floor = dict(window_complete=True, min_available_bytes=50 << 30)
    sizes = {r: size << 30 for r, size in config['store'].items()}
    initial['memory'].update(prefill=floor.copy(), decode=floor.copy(), host_kv_pin_mode='anonymous_fallback',
                             host_kv_resident_bytes={'P': bytes_, 'D': 0}, host_kv_registered_pinned_bytes={'P': 0, 'D': 0},
                             weight_store_configured_pool_bytes=sizes.copy(), weight_store_registered_pinned_bytes=sizes.copy())
    with TemporaryDirectory() as tmp:
        root = Path(tmp)
        for i, code in enumerate(sequence):
            target = root/f'{i:02d}-{code}'
            target.mkdir()
            if not i:
                (target/'cold-admission.json').write_text(json.dumps({r: dict(resident_ratio=.009) for r in sizes}))
            for name in ('target-before', 'target-after-response'):
                (target/f'{name}.json').write_text(json.dumps({r: dict(ok=True, step=i, run_id=run,
                                                                      weight_pages={}, standby={}) for r in sizes}))
        check = lambda result: check_extreme(result, root)
        assert check(initial)['host_kv_return_512'] == (0 if cold else 4)
        if cold:
            first = root/f'00-{cold}/cold-admission.json'
            first.write_text(json.dumps({'P': dict(resident_ratio=.009), 'D': dict(resident_ratio=.01)}))
            reject(check, initial, 'single cold start accepted 1% Decode residency')
            first.write_text(json.dumps({r: dict(resident_ratio=.009) for r in sizes}))
        for field, value in [('window_complete', False), ('min_available_bytes', (50 << 30)-1)]:
            bad = deepcopy(initial)
            bad['memory']['decode'][field] = value
            reject(check, bad, f'EXT accepted corrupted {field}')
        if baseline == 'B1':
            bad = deepcopy(initial)
            bad['memory']['weight_store_configured_pool_bytes']['D'] -= 1
            reject(check, bad, 'EXT accepted changed Decode Store capacity')
            import time
            for store_gib in config['store'].values():
                raw = dict(mem_pool_size=store_gib << 30, chunk_size=STORE_BLOCK_BYTES)
                with (patch('v6_sidecars.check_b1_memory'), patch('v6_sidecars.b1_memory_policy', return_value=True),
                      patch('v6_sidecars.docker_scope') as scope, patch('v6_sidecars.scope_populated', return_value=True),
                      patch('v6_sidecars.socket.create_connection'), patch('v6_sidecars.save'),
                      patch('v6_sidecars.docker', return_value=json.dumps(raw))):
                    scope.return_value.is_dir.return_value = True
                    call = lambda size: wait_ready('store', root, 'mock', {}, time.time()+5, ['--entrypoint','python3'], size)
                    assert call(store_gib)['pool_gib'] == store_gib
                    reject(call, store_gib+1, 'Store readiness accepted a mismatched RPC capacity')
    return dict(passed=True, group=config['group'], pool_gib=gib, store_gib=config['store'], cold_start_model=cold,
                cases=['both LMCache modes and invalid coverage', 'EXT sequence, both KV criteria and short release',
                       'observed MemAvailable and independent sample completeness', 'role Store RPC match for B1'])


if __name__ == '__main__':
    print(json.dumps(run_checks(Path(sys.argv[1]).resolve(strict=True))))
