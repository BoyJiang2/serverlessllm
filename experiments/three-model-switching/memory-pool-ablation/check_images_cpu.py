"""Parse the EXT worker commands in both actual images with GPU devices hidden."""
from pathlib import Path
import json
import subprocess
import sys

from preflight import digest, read, save


def main(root, role, group):
    runtime = root/'runtime'/group
    sys.path.insert(0, str(runtime))
    from v6_local_worker import docker_env
    from v6_worker_command import command

    env, docker_root = docker_env(role)
    evidence = root/'receipts/preflight-r3'/f'CPU-{group}-{role}'
    out = evidence/'fixed-image-cpu-r2'
    out.mkdir(exist_ok=False)
    plan = read(evidence/'plan.json')
    if plan['role'] != role:
        raise ValueError('worker plan belongs to the other host')
    done = set()
    rows = []
    for step in plan['steps']:
        action, model = step['action'], step['model']
        if action == 'wake_checkpoint_same_worker' or (action,model) in done:
            continue
        done.add((action,model))
        worker = evidence/f"worker-{step['step']}.json"
        spec = read(worker)
        argv = command(worker)
        driver = Path('/lib/x86_64-linux-gnu/libcuda.so.1').resolve(strict=True)
        image_index = argv.index(spec['image_id'])
        # CuMem 的扩展导入需要驱动动态库。仍用 runc 且隐藏全部设备节点。
        library = '/opt/pd-cpu-driver'
        argv[image_index:image_index] = ['--mount', f'type=bind,src={driver},dst={library}/libcuda.so.1,readonly',
                                        '-e', f"LD_LIBRARY_PATH={library}:{spec['environment'].get('LD_LIBRARY_PATH','')}"]
        if ('--gpus' in argv or '--device' in argv or 'NVIDIA_VISIBLE_DEVICES=void' not in argv
                or argv[argv.index('--runtime')+1] != 'runc' or argv[argv.index('--network')+1] != 'none'):
            raise ValueError('fixed-image CPU check must hide devices and disable container networking')
        with (out/f"{step['step']}.log").open('xb') as log:
            result = subprocess.run(argv, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                    timeout=90, check=False)
            log.write(result.stdout)
        if result.returncode:
            raise RuntimeError(f"{role}/{model}/{action} failed with rc={result.returncode}; see {out}/{step['step']}.log")
        candidates = [json.loads(line) for line in result.stdout.decode().splitlines() if line.startswith('{')]
        match, = [row for row in candidates if row.get('execution') == 'cpu_import']
        if (match['role'],match['model']) != (role,model):
            raise ValueError('wrong role or model in the real-image import receipt')
        rows.append(dict(step=step['step'], action=action, image=spec['image_id'], worker_sha256=digest(worker),
                         cli=match, log_sha256=digest(out/f"{step['step']}.log")))
    save(out/'result.json',dict(passed=True,role=role,group=group,checked=len(rows),docker_root=docker_root,
                               matrix_sha256=plan['matrix_sha256'], launch_mode='cpu_only',
                               driver_library=dict(path=str(driver),sha256=digest(driver)),checks=rows))


if __name__ == '__main__':
    main(Path(sys.argv[1]).resolve(strict=True),sys.argv[2],sys.argv[3])
