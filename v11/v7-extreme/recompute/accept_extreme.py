"""Checks specific to the EXT corpus after the native v7 round checks."""
from pathlib import Path

from v6_plan import BASE, digest, read


def check_extreme(result, root):
    lock = BASE/'extreme-config-lock.json'
    tier = read(lock)
    if (result['extreme_tier'] != tier or result['extreme_lock_sha256'] != digest(lock)
            or result['baseline'] != tier['baseline'] or result['sequence'] != 'EXT'):
        raise ValueError('result does not match the frozen EXT configuration')
    memory = result['memory']
    for node in ('prefill', 'decode'):
        if memory[node]['window_complete'] is not True or memory[node]['min_available_bytes'] < 50 << 30:
            raise ValueError(f'{node} memory observation or 50 GiB floor did not pass')
    host_kv = tier['host_kv']['P'] << 30
    mode = memory['host_kv_pin_mode']
    pins = memory['host_kv_registered_pinned_bytes']
    if (mode not in {'cuda_pinned', 'anonymous_fallback'}
            or memory['host_kv_resident_bytes'] != {'P': host_kv, 'D': 0}
            or pins != {'P': host_kv if mode == 'cuda_pinned' else 0, 'D': 0}):
        raise ValueError('LMCache residency and registration mode differ from the EXT result')
    if tier['baseline'] == 'B1':
        sizes = {role: gib << 30 for role, gib in tier['store'].items()}
        if (memory['weight_store_configured_pool_bytes'] != sizes
                or memory['weight_store_registered_pinned_bytes'] != sizes):
            raise ValueError('Store RPC or native registration differs from the asymmetric role lock')
    model = tier.get('cold_start_model', 'K')
    cold_only = 'cold_start_model' in tier
    if cold_only and [(s['model'], s['action']) for s in result['segments']] != [(model, 'load_safetensors_cold')]:
        raise ValueError('single cold start must include just the requested native SafeTensors load')
    first = read(root/f'00-{model}/cold-admission.json')
    if any(not 0 <= first[role]['resident_ratio'] < .01 for role in ('P', 'D')):
        raise ValueError('SafeTensors cold admission was not satisfied')
    for segment in result['segments']:
        index, code = segment['step'], segment['model']
        step = root/f'{index:02d}-{code}'
        for name in ('target-before', 'target-after-response'):
            row = read(step/f'{name}.json')
            if set(row) != {'P', 'D'} or any(
                v.get('ok') is not True or v['step'] != index or v['run_id'] != result['run_id']
                or (name == 'target-before' and index and 'weight_pages' not in v)
                or (name == 'target-before' and 'standby' not in v)
                for v in row.values()
            ):
                raise ValueError(f'{name} receipt missing for EXT step {index+1}')
    if cold_only:
        return dict(first_cold={role: first[role]['resident_ratio'] for role in ('P','D')},
                    gold=1, cross_model_zero_hit=0, host_kv_return_512=0, host_kv_mode=mode,
                    cold_start_model=model, main_run_id=tier['main_run_id'])
    return dict(first_cold={role: first[role]['resident_ratio'] for role in ('P','D')},
                gold=7, cross_model_zero_hit=6, host_kv_return_512=4, host_kv_mode=mode,
                b1_kimi_first_store_segment=4 if tier['baseline']=='B1' else None)
