"""Run the two GLM-5.3 SafeTensors arms with the existing independent guard."""

import argparse
import fcntl
import hashlib
import json
import os
import socket
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

from functools import partial


ROOT = Path(__file__).resolve().parent
BASE = ROOT.parent
BENCH = BASE.parent / 'code/benchmarks'
IMAGE = 'glm53-qualification:v0.30.0-5f5e53521684'
CPU_IMAGE = 'sha256:7d6a368950d1685904baf87e86a2aa7f367c381901cf4a475936d03f2674ad6d'
MODEL = '/mnt/raid/models/GLM-5.3'
PURPOSE = 'shared-store-validation'
sys.path.insert(0, str(BASE / 'v7'))
from v7_admission import deadline_ns


def call(*args, timeout=30):
    return subprocess.check_output(args, text=True, timeout=timeout).strip()


def write(path, value):
    with path.open('x') as stream:
        json.dump(value, stream, indent=2)
        stream.write('\n')


def gpu_state():
    gpu = call('nvidia-smi', '--query-gpu=uuid,memory.used', '--format=csv,noheader,nounits')
    apps = call('nvidia-smi', '--query-compute-apps=pid', '--format=csv,noheader,nounits')
    rows = [row.split(', ') for row in gpu.splitlines()]
    assert len(rows) == 8 and len({uuid for uuid, _ in rows}) == 8
    return [uuid for uuid, _ in rows], [int(mib) for _, mib in rows], apps.splitlines()


def observe_release(output, original):
    begin = time.monotonic()
    zero_from = None
    with (output / 'release.jsonl').open('x') as stream:
        while time.monotonic() - begin < 240:
            uuids, memory, apps = gpu_state()
            ns = time.monotonic_ns()
            stream.write(json.dumps(dict(ns=ns, memory_mib=memory, apps=apps, uuids=uuids)) + '\n')
            stream.flush()
            if uuids == original and memory == [0] * 8 and not apps:
                zero_from = ns if zero_from is None else zero_from
                if ns - zero_from >= 60e9:
                    return (ns - zero_from) / 1e9
            else:
                zero_from = None
            time.sleep(1)
    raise RuntimeError('eight-card release observation did not qualify')


def verified_weights(config, deadline):
    model = Path(config['engine']['model'])
    assets = json.loads((ROOT / 'checkpoint-candidate.json').read_bytes())
    for row in assets['files']:
        assert time.monotonic_ns() < deadline
        path = model / row['file']
        prior = path.stat()
        assert (prior.st_size, prior.st_mtime_ns) == (row['size'], row['mtime_ns']), path
        digest = hashlib.sha256()
        with path.open('rb') as stream:
            for chunk in iter(partial(stream.read, 32 * 1024**2), b''):
                assert time.monotonic_ns() < deadline
                digest.update(chunk)
        after = path.stat()
        assert digest.hexdigest() == row['upstream_sha256'] and (prior.st_ino, prior.st_size, prior.st_mtime_ns) == (
            after.st_ino, after.st_size, after.st_mtime_ns), path
        yield dict(path=str(path), sha256=digest.hexdigest(),
                   stat=dict(bytes=after.st_size, device=after.st_dev, inode=after.st_ino, mtime_ns=after.st_mtime_ns))


def verify_weights_once(deadline):
    inventory = ROOT / 'verified-weights.json'
    with (ROOT / 'verified-weights.lock').open('a') as lock:
        while True:
            assert time.monotonic_ns() < deadline, 'weight verification deadline elapsed'
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                time.sleep(2)
        if not inventory.exists():
            start = time.monotonic_ns()
            log = ROOT / ('weight-verification-' + datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ') + '.jsonl')
            records = []
            with log.open('x') as stream:
                for row in verified_weights(dict(engine=dict(model=MODEL)), deadline):
                    records.append(row)
                    stream.write(json.dumps(row) + '\n')
                    stream.flush()
            pending = inventory.with_suffix('.pending')
            write(pending, dict(kind='safetensors_inputs', files=records,
                                elapsed_seconds=(time.monotonic_ns()-start)/1e9, source_log=log.name))
            pending.rename(inventory)
        result = json.loads(inventory.read_bytes())
        expected = json.loads((ROOT / 'checkpoint-candidate.json').read_bytes())['files']
        assert len(expected) == len(result['files']) == 141
        for frozen, observed in zip(expected, result['files']):
            path = Path(MODEL) / frozen['file']
            stat = path.stat()
            assert str(path) == observed['path'] and observed['sha256'] == frozen['upstream_sha256']
            assert observed['stat'] == dict(bytes=stat.st_size, device=stat.st_dev, inode=stat.st_ino,
                                            mtime_ns=stat.st_mtime_ns), path
        return result


def run_arm(mode, root, manifest, deadline, config):
    output = root / ('glm53-sf-' + mode)
    output.mkdir()
    run_id = root.name + '-' + mode
    arm_deadline = min(deadline, time.monotonic_ns() + 2400 * 10**9)
    start_prep = time.monotonic_ns()
    model = config['engine']['model']
    binding = lambda source, target: ['-v', f'{source}:{target}:ro']
    uuids, memory, apps = gpu_state()
    assert not apps and max(memory) <= 16
    cid = None
    guard = None
    lease = None
    activated = False
    result = dict(run_id=run_id, condition='sf_' + mode, qualified=False)
    try:
        # File pages faulted by the preheater are charged to its cgroup.
        preheater_memory = '960g' if mode == 'hot' else '4g'
        cache_command = ['docker', 'run', '--rm', '--runtime=runc', '--network', 'none', '--cpus', '4',
                        '--memory', preheater_memory, '--memory-swap', preheater_memory,
                        '--cap-drop', 'ALL', '--cap-add', 'FOWNER',
                        *binding(model, model), *binding(ROOT, '/control'), *binding(BENCH, '/observer'),
                        '-v', f'{output}:/output', '-e', 'PYTHONPATH=/observer', '--entrypoint',
                        '/opt/sllm-v4/bin/python', CPU_IMAGE, '-B', '/control/cache_admission.py',
                        '/control/' + manifest.relative_to(ROOT).as_posix(), '/output/page-cache', mode,
                        str(arm_deadline)]
        if mode == 'hot':
            cache_command[2:2] = ['-i', '--name', run_id+'-lease', '--ulimit', 'memlock=-1:-1']
            with (output / 'lease.log').open('x') as log:
                lease = subprocess.Popen(cache_command + ['--hold'], stdin=subprocess.PIPE,
                                         stdout=log, stderr=subprocess.STDOUT)
            while not (output / 'page-cache/lease-locked.json').exists():
                assert lease.poll() is None and time.monotonic_ns() < arm_deadline, 'locked hot cache admission failed'
                time.sleep(.2)
        else:
            subprocess.run(cache_command, check=True, timeout=max(1, (arm_deadline-time.monotonic_ns())/1e9))
        cid = call('docker', 'create', '--network', 'none', '--ipc', 'host', '--pull', 'never',
                   '--gpus', '"device=' + ','.join(uuids) + '"', '--cpus', '32', '--memory', '1400g',
                   '--pids-limit', '4096', '--ulimit', 'memlock=-1:-1', '--user', f'{os.getuid()}:{os.getgid()}',
                   '--label', 'sllm.v4.guard=' + PURPOSE, '--name', run_id,
                   *binding(model, model), *binding(ROOT, '/control'),
                   *binding(ROOT / 'base_loader.py', config['loader_module_path']),
                   '-v', f'{output}:/output', *binding('/etc/passwd', '/etc/passwd'),
                   '-e', 'HOME=/output', '-e', 'HF_HUB_OFFLINE=1', '-e', 'CUDA_VISIBLE_DEVICES=0,1,2,3,4,5,6,7',
                   '--entrypoint', config['python'], IMAGE, '-B', '/control/native_worker.py', timeout=60)
        info, = json.loads(call('docker', 'inspect', cid))
        assert info['Image'] == config['image_id'] and info['HostConfig']['DeviceRequests'][0]['DeviceIDs'] == uuids
        write(output / 'container-created.json', dict(id=cid, image=info['Image'], gpus=uuids))
        with (output / 'guard.log').open('x') as guard_log, (output / 'backend.log').open('x') as log:
            guard = subprocess.Popen([sys.executable, '-B', str(BASE / 'sequence_guard.py'), cid,
                                      str(arm_deadline), str(output / 'guard'), '--purpose', PURPOSE],
                                     stdout=guard_log, stderr=subprocess.STDOUT, start_new_session=True,
                                     env=dict(os.environ, PYTHONPATH=str(BASE / 'full-preparation/v4-source/sllm_store')))
            until = time.monotonic()+30
            while not (output / 'guard/armed.json').is_file():
                assert guard.poll() is None and time.monotonic() < until
                time.sleep(.1)
            activated = True
            with subprocess.Popen(['docker', 'start', '--attach', cid], stdout=log, stderr=subprocess.STDOUT) as job:
                until = time.monotonic()+120
                while not (output / 'waiting.json').is_file():
                    assert job.poll() is None and time.monotonic() < until
                    time.sleep(.1)
                activation = time.monotonic_ns()
                (output / 'start-model').touch(exist_ok=False)
                assert job.wait(timeout=max(1, (arm_deadline-time.monotonic_ns())/1e9)) == 0
            assert guard.wait(timeout=15) == 0
        response = json.loads((output / 'business-response.json').read_bytes())
        assert json.loads((output / 'business-checks.json').read_bytes())['passed']
        ranks = []
        for rank in range(8):
            begin, end = [json.loads(row) for row in (output / f'weight-load-rank-{rank}.jsonl').read_text().splitlines()]
            assert begin['event'] == 'begin' and end['event'] == 'end' and begin['rank'] == end['rank'] == rank
            assert activation <= begin['ns'] < end['ns'] <= response['received_ns']
            ranks.append(dict(rank=rank, begin_ns=begin['ns'], end_ns=end['ns']))
        result.update(prep_seconds=(activation-start_prep)/1e9, start_ns=activation,
                      response_ns=response['received_ns'], elapsed_seconds=(response['received_ns']-activation)/1e9,
                      weight_seconds=(max(r['end_ns'] for r in ranks)-min(r['begin_ns'] for r in ranks))/1e9,
                      ranks=ranks)
    except BaseException as error:
        result['error'] = repr(error)
        raise
    finally:
        try:
            try:
                if cid is not None:
                    call('docker', 'rm', '-f', cid, timeout=60)
            finally:
                try:
                    if lease is not None:
                        lease.stdin.close()
                        try:
                            code = lease.wait(timeout=120)
                        except subprocess.TimeoutExpired:
                            call('docker', 'rm', '-f', run_id+'-lease', timeout=60)
                            raise
                        if activated:
                            assert code == 0 and (output / 'page-cache/lease-released.json').exists()
                finally:
                    if activated:
                        result['release_seconds'] = observe_release(output, uuids)
            result['qualified'] = 'elapsed_seconds' in result and result.get('release_seconds', 0) >= 60
        except BaseException as error:
            result['cleanup_error'] = repr(error)
            raise
        finally:
            write(output / 'qualification.json', result)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('admission', type=Path, nargs='?')
    parser.add_argument('--verify-weights', action='store_true')
    parser.add_argument('--after-passed-cold', type=Path)
    args = parser.parse_args()
    assert socket.gethostname() == '@@P_HOST@@'
    if args.verify_weights:
        result = verify_weights_once(time.monotonic_ns() + 5400 * 10**9)
        print('Verified weight shards:', len(result['files']), flush=True)
        return
    if args.admission is None:
        parser.error('booking admission required')
    admission = json.loads(args.admission.read_bytes())
    deadline = deadline_ns(admission, dict(booking_id='bk-20261118T0328-27c995ad'), 1800)
    config = json.loads((ROOT / 'native.json').read_bytes())
    if args.after_passed_cold:
        previous = args.after_passed_cold.resolve()
        assert previous.parent == ROOT / 'runs'
        assert json.loads((previous / 'engine.json').read_bytes()) == config
        cold = json.loads((previous / 'glm53-sf-cold/qualification.json').read_bytes())
        assert cold['qualified'] and cold['release_seconds'] >= 60
    assert call('docker', 'image', 'inspect', IMAGE, '--format', '{{.Id}}') == config['image_id']
    assert hashlib.sha256((ROOT / 'base_loader.py').read_bytes()).hexdigest() == config['overlay_sha256']
    model = Path(config['engine']['model'])
    for name, digest in config['metadata_sha256'].items():
        assert hashlib.sha256((model / name).read_bytes()).hexdigest() == digest, name
    with (BASE / 'v11/active.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        stamp = datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')
        root = ROOT / 'runs' / ('glm53-native-' + stamp)
        root.mkdir(parents=True)
        write(root / 'admission.json', admission)
        write(root / 'engine.json', config)
        if args.after_passed_cold:
            write(root / 'continued-from.json', dict(cold_qualification=str(previous / 'glm53-sf-cold/qualification.json')))
        try:
            uuids, memory, apps = gpu_state()
            available = int(next(row.split()[1] for row in Path('/proc/meminfo').read_text().splitlines()
                                 if row.startswith('MemAvailable:'))) * 1024
            write(root / 'preflight.json', dict(uuids=uuids, memory_mib=memory, apps=apps, available_bytes=available))
            assert not apps and max(memory) <= 16 and available >= 1400 * 1024**3
            manifest = root / 'verified-weights.json'
            write(manifest, verify_weights_once(deadline))
            for mode in (('hot',) if args.after_passed_cold else ('cold', 'hot')):
                run_arm(mode, root, manifest, deadline, config)
        except BaseException as error:
            write(root / 'failure.json', dict(run_id=root.name, error=repr(error), failed_ns=time.monotonic_ns()))
            raise


if __name__ == '__main__':
    main()
