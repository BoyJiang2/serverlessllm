"""Render and verify the real launch commands without starting containers."""
from argparse import ArgumentParser
from hashlib import sha256
import json
from pathlib import Path
import socket
import subprocess
import sys
import time


def read(path):
    return json.loads(path.read_bytes())


def save(path, value):
    with path.open('x', encoding='utf-8') as target:
        json.dump(value, target, indent=2, sort_keys=True)
        target.write('\n')


def digest(path):
    return sha256(path.read_bytes()).hexdigest()


def mount_and_weights(native, runtime, out, parent_hashes):
    from v7_disk_ledger import nvme_preflight, verify_nvme_manifest

    mount = nvme_preflight(json.dumps(native).encode())
    mount['lock_sha256'] = digest(runtime/'nvme-config-lock.json')
    mount_path = out/'mounts.json'
    save(mount_path, mount)
    prior = read(parent_hashes)
    if prior['schema'] != 'v7-nvme-weight-sha256' or prior['role'] != native['role'] or prior['passed'] is not True:
        raise ValueError('archived weight hash receipt has the wrong role or status')
    weight_path = out/'weights.json'
    # verify_nvme_manifest rechecks the inode, timestamps, path, size and file coverage before reuse.
    save(weight_path, prior | {'mount_receipts': [dict(path=str(mount_path), sha256=digest(mount_path))],
                              'source_receipt': dict(path=str(parent_hashes), sha256=digest(parent_hashes))})
    return verify_nvme_manifest(native, runtime, mount_path, weight_path)


def collect(runtime, out, parent_hashes, *, dry_id, main_result=None):
    from v6_admission import decode_snapshot
    from v6_local_worker import plan, preflight
    from v6_plan import NODES
    from v6_sidecars import interleave_lmcache, launch_plan, service_names, store_command
    from v6_worker_command import command
    from v7_phase_a import cuda_graph_enabled

    out.mkdir(parents=True, exist_ok=False)
    role = NODES[socket.gethostname().split('.')[0]]
    native = plan(dry_id, 'EXT', role, None)
    cold_model = native['extreme_tier'].get('cold_start_model')
    if cold_model:
        if not main_result:
            raise ValueError('single cold start requires the main run evidence')
        main = read(main_result)
        original = read(main_result.parent/f'plan-{role}.json')
        worker = native['workers'][cold_model]
        frozen = original['workers'][cold_model]
        worker_id = f'{dry_id}-{role}-{cold_model}'
        original_id = f"{main['run_id']}-{role}-{cold_model}"
        stable_worker = json.loads(json.dumps(worker).replace(worker_id, original_id))
        timeout = native['extreme_tier'].get('v4_mq_timeout_s')
        if timeout and role=='P':
            connectors = stable_worker['engine']['kv_transfer_config']['kv_connector_extra_config']['connectors']
            client, = (entry for entry in connectors if entry['kv_connector']=='LMCacheMPConnector')
            if cold_model!='D' or client['kv_connector_extra_config'].pop('lmcache.mp.mq_timeout') != timeout:
                raise ValueError('V4 cold-start retry does not carry the expected MQ timeout')
        if (fd := native['extreme_tier'].get('v4_fd_retry')) and role=='P':
            mounts = stable_worker['mounts_ro']
            overlay = runtime/'v4_sleep_transport.py'
            item = dict(source=str(overlay), target='/pd-v4-prefill/v4_sleep_transport.py')
            mounts.remove(item)
            parent, = (m for m in mounts if m['target']=='/pd-v4-prefill')
            if (cold_model != 'D' or digest(overlay) != fd['overlay_sha256']
                    or digest(Path(parent['source'])/overlay.name) != fd['original_sha256']):
                raise ValueError('V4 cold-start retry does not carry the pinned FD transport')
        if (main['passed'] is not True or main['run_id'] != native['extreme_tier']['main_run_id']
                or original['role'] != role or original['run_id'] != main['run_id']
                or native['host_kv_gib'] != original['host_kv_gib']
                or native['weight_store_gib'] != original['weight_store_gib']
                or native.get('store_sidecar') != original.get('store_sidecar')
                or stable_worker != frozen or set(native['workers']) != {cold_model}
                or native['steps'] != [dict(step=0, model=cold_model, old_model=None,
                                            action='load_safetensors_cold', measurement='first_cold_start')]):
            raise ValueError('single cold start changes more than the requested model and step count')
    save(out/'plan.json', native)
    image_inventory = preflight(native)
    inventory = None
    if cold_model:
        # CPU 渲染复用既有 UUID，实时空卡检查仍由派发门禁完成。
        inventory = parent_hashes.with_name('dry-run.json')
        prior = read(inventory)
        if prior['role'] != role or prior['passed'] is not True or prior['launched_containers'] != 0:
            raise ValueError('invalid prior device identities for CPU rendering')
        gpus, raw_apps = prior['gpus'], None
    else:
        raw_gpus = subprocess.check_output(['nvidia-smi','--query-gpu=index,uuid,name,memory.used',
                                          '--format=csv,noheader,nounits'], text=True, timeout=8)
        raw_apps = subprocess.check_output(['nvidia-smi','--query-compute-apps=pid',
                                          '--format=csv,noheader,nounits'], text=True, timeout=8)
        gpus = decode_snapshot(raw_gpus, raw_apps)
    uuids = [g['uuid'] for g in gpus]
    workers, services = {}, {}
    for step in native['steps']:
        code, index = step['model'], step['step']
        if step['action'] == 'wake_checkpoint_same_worker':
            workers[index] = {'action': step['action'], 'model': code}
            continue
        spec = native['store_workers' if step['action']=='start_store_new_worker' else 'workers'][code]
        spec_path = out/f'worker-{index}.json'
        save(spec_path, spec)
        argv = command(spec_path, run_id=dry_id, uuids=uuids, deadline_wall=time.time()+600)
        engine = spec['engine']
        graph = engine.get('compilation_config') or {}
        if role == 'P' and graph.get('cudagraph_mode') != 'NONE' or (
            role == 'D' and (not cuda_graph_enabled(engine) or graph.get('max_cudagraph_capture_size') != 32)
        ):
            raise ValueError(f'{role}/{code} worker Graph configuration differs from the frozen role policy')
        env = spec['environment']
        if (env.get('UCX_IB_GID_INDEX') != '3' or env.get('UCX_IB_ROCE_REACHABILITY_MODE') != 'route'
                or code == 'G' and env.get('NCCL_IB_DISABLE') != '1'):
            raise ValueError(f'{role}/{code} transport settings differ from the EXT specification')
        expected_context, expected_batched, expected_gpu = {
            'K': (262144, 16384, .72), 'G': (65536, 16384, .72), 'D': (131072, 8192, .81 if role=='P' else .85),
        }[code]
        if (engine['tensor_parallel_size'], engine.get('data_parallel_size', 1), engine.get('pipeline_parallel_size', 1),
            engine['max_model_len'], engine['max_num_batched_tokens'], engine['gpu_memory_utilization'],
            engine['max_num_seqs'], engine['enable_prefix_caching']) != (
                8, 1, 1, expected_context, expected_batched, expected_gpu, 256 if role=='P' else 512, True):
            raise ValueError(f'{role}/{code} worker settings differ from the EXT specification')
        workers[index] = dict(action=step['action'], model=code, argv=argv, engine=engine)
    if role == 'P':
        gib = native['host_kv_gib']
        argv = interleave_lmcache(launch_plan(dry_id, uuids, pool_gib=gib)['argv'])
        if not ('--interleave=0,1' in argv and f'LMCACHE_MAX_LOCAL_CPU_SIZE={gib}.0' in argv
                and argv[argv.index('--l1-size-gb') + 1] == argv[argv.index('--l1-init-size-gb') + 1] == str(gib)):
            raise ValueError('LMCache argv differs from the EXT capacity or NUMA policy')
        services['lmcache'] = argv
    if native['baseline'] == 'B1':
        argv = store_command(native['store_sidecar'], dry_id, uuids)
        if int(argv[argv.index('--pool')+1]) != native['weight_store_gib'] << 30:
            raise ValueError('Store argv differs from the EXT role capacity')
        services['store'] = argv
    if set(services) != set(service_names(role, native['baseline'])):
        raise ValueError('unexpected sidecar set')
    if any(not {'max-size=100m', 'max-file=3'} <= set(argv) for argv in services.values()):
        raise ValueError('sidecar log rotation differs')
    paths = mount_and_weights(native, runtime, out, parent_hashes)
    save(out/'dry-run.json', dict(passed=True, launched_containers=0, run_id=dry_id, role=role,
                                  tier=native['extreme_tier'], lock_sha256=native['extreme_lock_sha256'],
                                  cold_start_model=cold_model,
                                  main_result_sha256=digest(main_result) if main_result else None,
                                  device_inventory=str(inventory) if inventory else None,
                                  gpus=gpus, compute_apps=raw_apps, image_inventory=image_inventory,
                                  workers=workers, services=services, mount_and_weight_proof=paths))


def main():
    parser = ArgumentParser(description=__doc__)
    parser.add_argument('runtime', type=Path)
    parser.add_argument('output', type=Path)
    parser.add_argument('parent_hashes', type=Path)
    parser.add_argument('--dry-id', required=True)
    parser.add_argument('--main-result', type=Path)
    args = parser.parse_args()
    runtime = args.runtime.resolve(strict=True)
    sys.path.insert(0, str(runtime))
    collect(runtime, args.output.resolve(), args.parent_hashes, dry_id=args.dry_id, main_result=args.main_result)


if __name__ == '__main__':
    main()
