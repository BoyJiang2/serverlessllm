"""Stage EXT runtimes from the two sealed NVMe runtime trees."""
from argparse import ArgumentParser
from hashlib import sha256
import json
from pathlib import Path
import re
import shutil

from tiers import SEQUENCE, SPEC_SHA256, TIERS, tier

PARENT = {
    "B1": "5dc5f4b7e574b34fcff1785c7f9a3bf0c0f72e5efcbc041fa3231ddc5868636f",
    "B2": "714f611d5527794c68d9bda0ec66889aea4df92615694bdc4e5559f76ef00287",
}


def digest(path):
    return sha256(path.read_bytes()).hexdigest()


def write(path, data):
    path.write_bytes((json.dumps(data, indent=2, sort_keys=True) + "\n").encode())


def edit(path, replacements):
    source = path.read_text(encoding="utf-8")
    for old, new in replacements:
        if old not in source:
            raise ValueError(f"frozen source drift at {path}: {old}")
        source = source.replace(old, new)
    path.write_bytes(source.encode())


def adapt_lifecycle(root, baseline):
    for name in ('v6_plan.py', 'v6_local_worker.py', 'v6_round.py', 'v6_sidecars.py'):
        path = root / name
        source = path.read_text(encoding='utf-8')
        source = re.sub(r"choices=\('S1',\s*'S2',\s*'S3'\)", "choices=('S1','S2','S3','EXT')", source)
        path.write_bytes(source.encode())
    edit(root/'v6_plan.py', [
        ("SITE = '/opt/sllm-v4/lib/python3.12/site-packages'",
         "RUN_ROOTS = {role: path/'pd-v7-extreme-tiers'/'runs' for role, path in LOCAL.items()}\n"
         "SITE = '/opt/sllm-v4/lib/python3.12/site-packages'"),
        ("assert matrix['protocol'] == 'v6' and matrix['host_kv']['prefill_gib'] == 813",
         "assert matrix['protocol'] == 'v6'\n"
         "    chosen = read(BASE/'extreme-config-lock.json')\n"
         "    if (sequence != 'EXT' or baseline != chosen['baseline'] or closure_model is not None\n"
         "            or not run_id or not run_id.startswith(chosen['run_prefix'])\n"
         "            or chosen['matrix_sha256'] != digest(MATRIX)\n"
         "            or chosen['worker_inputs_sha256'] != digest(BASE/'s1-workers.json')):\n"
         "        raise ValueError('plan does not match its EXT configuration lock')"),
        (r"-S[123]-\d{8}T\d{6}Z", r"-(?:S[123]|EXT-0[1-5])-\d{8}T\d{6}Z"),
        ("host_kv_gib=813 if role == 'P' else 0, weight_store_gib=0,",
         "host_kv_gib=chosen['host_kv'][role], weight_store_gib=chosen['store'][role],\n"
         "                  extreme_tier=chosen, extreme_lock_sha256=digest(BASE/'extreme-config-lock.json'),"),
        ("result['weight_store_gib'] = 864\n        ", ""),
        ("result['store_sidecar'] = store.sidecar(role)",
         "sidecar = store.sidecar(role)\n"
         "        gib = result['weight_store_gib']\n"
         "        sidecar['engine_argv'][sidecar['engine_argv'].index('--pool') + 1] = str(gib << 30)\n"
         "        # 与已验收的 864 GiB 容器保持相同的 192 GiB 开销余量。\n"
         "        sidecar['docker'].update(memory=f'{gib+192}g', memory_swap=f'{gib+192}g')\n"
         "        result['store_sidecar'] = sidecar"),
    ])
    edit(root/'v7_phase_a.py', [
        (r"(S[123])-\d{8}T", r"(S[123]|EXT)(?:-0[1-5])?-\d{8}T"),
        (r"(CLOSURE|S[123])-\d{8}T", r"(CLOSURE|S[123]|EXT)(?:-0[1-5])?-\d{8}T"),
        ('"S3": "DKGKDGD"}', f'"S3": "DKGKDGD", "EXT": "{SEQUENCE}"}}'),
        *([('in {"S1", "S2", "S3"}', 'in {"S1", "S2", "S3", "EXT"}')] if baseline == 'B1' else []),
        ('or plan["weight_store_gib"] != 0 or plan["host_kv_gib"] != (813 if role == "P" else 0)\n',
         'or plan["weight_store_gib"] != 0 or plan["host_kv_gib"] != plan["extreme_tier"]["host_kv"][role]\n'),
        ('or plan["role"] not in {"P", "D"} or plan["weight_store_gib"] != 864 or plan["end_release_s"] != 60\n'
         '            or plan["host_kv_gib"] != (813 if plan["role"] == "P" else 0)',
         'or plan["role"] not in {"P", "D"} or plan["end_release_s"] != 60\n'
         '            or plan["weight_store_gib"] != plan["extreme_tier"]["store"][plan["role"]]\n'
         '            or plan["host_kv_gib"] != plan["extreme_tier"]["host_kv"][plan["role"]]'),
        ('expected a fresh formal B2 sequence and the frozen 813 GiB pool geometry', 'formal B2 plan does not match the EXT pool geometry'),
    ])
    edit(root/'v6_round.py', [
        ("'matrix_sha256','steps','weight_store_gib')", "'matrix_sha256','steps','extreme_tier','extreme_lock_sha256')"),
        ("or (p['host_kv_gib'],d['host_kv_gib'])!=(813,0)",
         "\n            or any(item[key+'_gib'] != item['extreme_tier'][field][role]\n"
         "                   for role,item in plans.items()\n"
         "                   for key,field in (('host_kv','host_kv'),('weight_store','store')))"),
        ("sides['P']['services']['lmcache']['pool_gib']!=813", "sides['P']['services']['lmcache']['pool_gib']!=p['host_kv_gib']"),
        ("one P-side 813 GiB Host KV pool", "one P-side configured Host KV pool"),
        ("memory=memory,release=released,errors=errors)",
         "memory=memory,release=released,errors=errors, extreme_tier=p['extreme_tier'],\n"
         "                    extreme_lock_sha256=p['extreme_lock_sha256'])"),
        ("    def rows(self, qualify_host_kv):", '''    def observe_extreme_target(self, step, index, *, after=False):
        name = 'target-after-response' if after else 'target-before'
        begin = time.monotonic_ns()
        seconds = remaining(self.deadline)
        def observe(role):
            args = ['python3','-B',BASE/'observe_target.py',self.roots[role]/'local-plan.json',index,seconds]
            if after:
                args.append('--jit-only')
            return self.action(role,args,step/f'{name}-{role}',seconds)
        evidence = both(observe)
        save(step/f'{name}.json', evidence)
        insist(evidence)
        if not after:
            count = len(self.worker_steps) if self.plan['baseline'] == 'B2' else 0
            save(step/'extreme-standby.json', dict(begin_monotonic_ns=begin,end_monotonic_ns=time.monotonic_ns(),
                 live_workers=count,sleeping_workers=count))

    def rows(self, qualify_host_kv):'''),
        ("after_sleep=lambda c,s:self.wait_old_memory(step,s))",
         "after_sleep=lambda c,s:self.wait_old_memory(step,s),\n"
         "                                    before_target=lambda: self.observe_extreme_target(step,index))"),
        ("after_stop=lambda c,s:self.wait_old_memory(step,s))",
         "after_stop=lambda c,s:self.wait_old_memory(step,s),\n"
         "                    before_target=lambda: self.observe_extreme_target(step,index))"),
        ("timing,gold,proof=self.qualify(model,index,step,activation,model in seen,qualify_host_kv)",
         "timing,gold,proof=self.qualify(model,index,step,activation,model in seen,qualify_host_kv)\n"
         "            self.observe_extreme_target(step,index,after=True)"),
        ('''        'save(root/"gpu-admission.json",data["admission"]); '\n''',
         '''        'save(root/"gpu-admission.json",data["admission"]); '\n'''
         '''        'save(root/"local-plan.json",data["plan"]); '\n'''),
        ("input=json.dumps(dict(admission=admission,key=key))", "input=json.dumps(dict(admission=admission,key=key,plan=round_.plans[role]))"),
        ("            if result['passed']:\n                try:",
         "            if result['passed']:\n                try:\n"
         "                    from accept_extreme import check_extreme\n"
         "                    result['extreme_acceptance']=check_extreme(result,round_.root)"),
    ])
    edit(root/'v6_switch.py', [
        ("*, after_sleep=None):", "*, after_sleep=None, before_target=None):"),
        ("        target_begin_ns = time.monotonic_ns()", "        if before_target is not None:\n            before_target()\n        target_begin_ns = time.monotonic_ns()"),
        ("*, after_stop=None, cold_first=True):", "*, after_stop=None, cold_first=True, before_target=None):"),
        ("        target_at = time.monotonic_ns()", "        if before_target is not None:\n            before_target()\n        target_at = time.monotonic_ns()"),
    ])
    if baseline == 'B1':
        edit(root/'v6_round.py', [(
            "sides[role]['services']['store']['pool_gib']!=864",
            "sides[role]['services']['store']['pool_gib']!=round_.plans[role]['weight_store_gib']"),
            ("formal B1 requires both 864 GiB Store pools", "formal B1 Store RPC capacity differs from the role plan")])
        store_plan = root/'b1-v6/store_plan.py'
        edit(store_plan, [("'PD-V6-B1-V7C-S3-'))", "'PD-V6-B1-V7C-S3-', 'PD-V6-B1-V7C-EXT-'))")])
        manifest = root/'b1-v6/SHA256SUMS'
        old_sha = digest(manifest)
        repin(manifest, root/'b1-v6', lambda name: name == 'store_plan.py')
        edit(root/'v6_plan.py', [(old_sha, digest(manifest))])
    tag = 'V7C' if baseline == 'B1' else 'V7B'
    edit(root/'v6_local_worker.py', [
        (f"'PD-V6-{baseline}-{tag}-S3-'))", f"'PD-V6-{baseline}-{tag}-S3-', 'PD-V6-{baseline}-{tag}-EXT-'))"),
        ("    if admission.get('matrix_sha256') != digest(MATRIX):",
         "    if admission.get('extreme_lock_sha256') != digest(BASE/'extreme-config-lock.json'):\n"
         "        raise ValueError('GPU admission does not bind the EXT configuration lock')\n"
         "    if admission.get('matrix_sha256') != digest(MATRIX):"),
    ])
    edit(root/'v6_admission.py', [
        ('from v6_plan import IP,', 'from v6_plan import BASE, IP,'),
        ("    gated(admission,run_id,'P')", "    admission['extreme_lock_sha256'] = digest(BASE/'extreme-config-lock.json')\n"
         "    gated(admission,run_id,'P')"),
    ])
    for name in ('sample_memory.py', 'cache_admission.py', 'phase1b_lmcache.py', 'pool-observe.py'):
        edit(root/name, [('pd-1p1d-baselines/runs', 'pd-1p1d-baselines/pd-v7-extreme-tiers/runs')])
    for name in ('v6_round.py', 'v6_local_worker.py', 'v6_sidecars.py', 'v6_observe.py', 'v6_worker_command.py'):
        path = root/name
        source = path.read_text(encoding='utf-8')
        source, count = re.subn(r"LOCAL\[([^\]]+)\]\s*/\s*'runs'", r"RUN_ROOTS[\1]", source)
        if not count or 'from v6_plan import ' not in source:
            raise ValueError(f'expected a local run path in {path}')
        path.write_bytes(source.replace('from v6_plan import ', 'from v6_plan import RUN_ROOTS, ', 1).encode())


def adapt_pools(root, baseline):
    pool = root/'phase1b_lmcache.py'
    pool.write_bytes((root/'pool-observe.py').read_bytes())
    edit(pool, [
        ('POOL_MODES = {384: "cuda_pinned", 813: "anonymous_fallback"}',
         '''def valid_size(gib):
    return type(gib) is int and (gib in (384, 813) or 0 < gib <= 1600)


'''),
        ('type(pool_gib) is not int or pool_gib not in POOL_MODES', 'not valid_size(pool_gib)'),
        ('Host KV size must be 384 or 813 GiB', 'invalid Host KV pool size'),
        ('if pool_gib != 813:', 'if "-EXT-" not in run_id and pool_gib != 813:'),
        ("PROJECT / 'phase1b_lmcache.py'", 'Path(__file__).resolve()'),
        ('"expected_mode": POOL_MODES[pool_gib],', ''),
        ('or record.get("mode") != POOL_MODES[pool_gib]',
         'or record.get("mode") not in {"cuda_pinned", "anonymous_fallback"}'),
        ('if pool_gib == 384:', 'if old or record.get("mode") == "cuda_pinned":'),
        ('        if old or record.get("mode") == "cuda_pinned":\n            if not full_registration(ranges, size):',
         '        receipt["mode"] = "cuda_pinned" if ranges else "anonymous_fallback"\n'
         '        if ranges:\n            if not full_registration(ranges, size):'),
        ('"mode": POOL_MODES[pool_gib], ', ''),
        ('384 GiB CUDA registration', 'CUDA registration'),
        ('813 GiB must show', 'anonymous fallback must show'),
        ('813 GiB fallback requires', 'anonymous fallback requires'),
        ('            with (output_path.parent/"numa-pool-pages.json").open("x") as evidence:\n'
         '                json.dump(dict(base_address=base,bytes=size,resident_bytes=resident_bytes(base,size),\n'
         '                               registered_pinned_bytes=0),evidence)\n'
         '                evidence.write("\\n")',
         '        resident = resident_bytes(base, size)\n'
         '        if resident != size:\n'
         '            raise ValueError("configured arena is not fully resident")\n'
         '        with (output_path.parent/"numa-pool-pages.json").open("x") as evidence:\n'
         '            json.dump(dict(base_address=base, bytes=size, resident_bytes=resident,\n'
         '                           registered_pinned_bytes=receipt["registered_pinned_bytes"]), evidence)\n'
         '            evidence.write("\\n")'),
        ('        modes = {f"{size}.0": size for size in POOL_MODES}\n'
         '        if selected not in modes:\n'
         '            raise ValueError("Host KV size must be 384.0 or 813.0 GiB")',
         '        if not re.fullmatch(r"[1-9]\\d*\\.0", selected) or not valid_size(int(selected[:-2])):\n'
         '            raise ValueError("invalid Host KV pool size")'),
        ('pool_gib=modes[selected]', 'pool_gib=int(selected[:-2])'),
        ('type=int, choices=POOL_MODES, default=POOL_GIB', 'type=int, default=POOL_GIB'),
    ])
    options = 'formal_worker_options' if baseline == 'B1' else 'formal_b2_lock_options'
    prior_store = ("        from v7_phase_a import formal_worker_options\n"
                   "        options = formal_worker_options(run_id,admission)\n"
                   "        spec = plan(run_id,sequence,role,closure,**options)['store_sidecar']" if baseline == 'B1'
                   else "        spec = plan(run_id,sequence,role,closure)['store_sidecar']")
    edit(root/'v6_sidecars.py', [
        ('STORE_POOL_BYTES = 864 << 30\n', ''),
        ('def wait_ready(service, run, cid, env, deadline, argv):',
         'def wait_ready(service, run, cid, env, deadline, argv, gib):'),
        ("check_pool_receipt(read(run/'lmcache/physical-pin.json'), 813)",
         "check_pool_receipt(read(run/'lmcache/physical-pin.json'), gib)"),
        ("l1['memory_total_bytes'] != 813 << 30", "l1['memory_total_bytes'] != gib << 30"),
        ('fresh 813 GiB pool', 'fresh configured pool'),
        ('dict(pool_gib=813, registered_pinned_bytes=', 'dict(pool_gib=gib, registered_pinned_bytes='),
        ('mem_pool_size=STORE_POOL_BYTES', 'mem_pool_size=gib << 30'),
        ('dict(pool_gib=864, chunk_bytes=', 'dict(pool_gib=gib, chunk_bytes='),
        ("    first, last = STORE_PIN_BEGIN.fullmatch(begin), STORE_PIN_DONE.fullmatch(done)",
         "    first, last = STORE_PIN_BEGIN.fullmatch(begin), STORE_PIN_DONE.fullmatch(done)\n"
         "    gib = ready['pool_gib']\n    configured = gib << 30"),
        ('(27648, STORE_BLOCK_BYTES, 864)', '(configured//STORE_BLOCK_BYTES, STORE_BLOCK_BYTES, gib)'),
        ("pin['configured_pool_bytes'] != STORE_POOL_BYTES or ready['pool_gib'] != 864",
         "pin['configured_pool_bytes'] != configured"),
        ('def start_one(run, role, service, argv, env, docker_root, deadline):',
         'def start_one(run, role, service, argv, env, docker_root, deadline, gib):'),
        ('wait_ready(service,run,cid,env,deadline,argv)', 'wait_ready(service,run,cid,env,deadline,argv,gib)'),
        ("    stock = 'type=bind,src=/home/boyjiang/pd-1p1d-baselines/phase1b_lmcache.py,dst=/pd1b.py,readonly'\n"
         "    witness = Path(__file__).resolve().with_name('pool-observe.py')\n"
         "    command[command.index(stock)] = f'type=bind,src={witness},dst=/pd1b.py,readonly'\n", ''),
        ("pages['bytes'] != 813 << 30", "pages['bytes'] != ready['pool_gib'] << 30"),
        ("pages['registered_pinned_bytes'] != 0 or ready['pin_mode'] != 'anonymous_fallback'",
         "pages['registered_pinned_bytes'] != ready['registered_pinned_bytes']"),
        ('813 GiB interleaved LMCache witness', 'interleaved LMCache witness'),
        ("    commands = {}\n    if 'lmcache' in names:\n        lmc = launch_plan(run_id,uuids,pool_gib=813)",
         f"    from v7_phase_a import {options}\n"
         f"    native = plan(run_id,sequence,role,closure,**{options}(run_id,admission))\n"
         "    commands = {}\n    sizes = {'lmcache': native['host_kv_gib'], 'store': native['weight_store_gib']}\n"
         "    if 'lmcache' in names:\n        lmc = launch_plan(run_id,uuids,pool_gib=sizes['lmcache'])"),
        (prior_store, "        spec = native['store_sidecar']"),
        ("start_one(run,role,name,commands[name],env,root,admission['deadline_wall'])",
         "start_one(run,role,name,commands[name],env,root,admission['deadline_wall'],sizes[name])"),
    ])
    edit(root/'v6_sidecars.py', [
        ("    delayed_exit = None\n    try:\n        docker(['stop', '-t', '30', cid], env, timeout=45)",
         "    delayed_exit = None\n"
         "    # 大 Store 逐块解除 CUDA 锁页，给正常析构留足时间。\n"
         "    grace = 210 if service == 'store' and '-EXT-03-' in run.name else 30\n"
         "    try:\n        docker(['stop', '-t', str(grace), cid], env, timeout=grace+15)"),
        ('# 864 GiB 锁页的驱动回收可能晚于 Docker stop；保留报错并等待同一容器退出。',
         '# 锁页回收可能晚于 Docker stop，保留报错并等待同一容器退出。'),
    ])
    if baseline == 'B1':
        edit(root/'v6_round.py', [
            ('            sidecar_stop_timeout=210 if b1 else 70',
             "            sidecar_stop_timeout = 390 if '-EXT-03-' in run_id else (210 if b1 else 70)"),
        ])
    edit(root/'v6_observe.py', [
        ('b1_abort_path, b1_memory_policy,', 'b1_abort_path, use_available_floor,'),
        ('if b1_memory_policy(run_id):', 'if use_available_floor(run_id):'),
        ("            check_pool_receipt(pin, 813)",
         "            check_pool_receipt(pin, read(BASE/'extreme-config-lock.json')['host_kv']['P'])\n"
         "            pages = read(handle.root/'lmcache/numa-pool-pages.json')\n"
         "            report['host_kv_pin_mode'] = pin['mode']\n"
         "            report['host_kv_resident_bytes'] = {'P': pages['resident_bytes'], 'D': 0}"),
        ('missing 813 GiB pool receipt', 'missing configured Host KV pool receipt'),
    ])


def repin(manifest, root, include):
    # Keep each existing manifest's path spelling and rehash only our modifications.
    rows = []
    for line in manifest.read_text().splitlines():
        before, name = line.split(maxsplit=1)
        rows.append(f'{digest(root/name) if include(name.removeprefix("./")) else before}  {name}\n')
    manifest.write_bytes(''.join(rows).encode())


def stage(source, dest, chosen):
    baseline = chosen['baseline']
    if digest(source/'SHA256SUMS') != PARENT[baseline]:
        raise ValueError('original runtime manifest differs from the accepted NVMe runtime')
    shutil.copytree(source, dest, ignore=shutil.ignore_patterns('__pycache__'))
    adapt_lifecycle(dest, baseline)
    adapt_pools(dest, baseline)
    matrix_file = dest/'configs/formal-matrix.json'
    matrix = json.loads(matrix_file.read_bytes())
    matrix['sequences']['EXT'] = list(SEQUENCE)
    matrix['host_kv']['prefill_gib'] = chosen['host_kv']['P']
    write(matrix_file, matrix)
    chosen = dict(chosen, matrix_sha256=digest(matrix_file), worker_inputs_sha256=digest(dest/'s1-workers.json'),
                  parent_runtime_sha256=PARENT[baseline], parent_nvme_lock_sha256=digest(source/'nvme-config-lock.json'))
    lock_file = dest/'nvme-config-lock.json'
    lock = json.loads(lock_file.read_bytes())
    write(dest/'extreme-config-lock.json', chosen)
    write(lock_file, lock | {'matrix_sha256': chosen['matrix_sha256'],
                            'extreme_lock_sha256': digest(dest/'extreme-config-lock.json')})
    changed = {'v6_plan.py', 'v7_phase_a.py', 'v6_round.py', 'v6_sidecars.py', 'v6_observe.py', 'v6_local_worker.py', 'v6_admission.py',
               'v6_worker_command.py', 'v6_switch.py',
               'sample_memory.py', 'cache_admission.py', 'phase1b_lmcache.py', 'pool-observe.py', 'configs/formal-matrix.json',
               'b1-v6/store_plan.py', 'b1-v6/SHA256SUMS', 'nvme-config-lock.json'}
    index = dest/'SHA256SUMS'
    repin(index, dest, lambda name: name in changed)
    new = ('extreme-config-lock.json', 'observe_target.py', 'accept_extreme.py')
    for name in new[1:]:
        shutil.copyfile(Path(__file__).with_name(name), dest/name)
    with index.open('ab') as file:
        for name in new:
            file.write(f'{digest(dest/name)}  {name}\n'.encode())


def stage_cold(source, dest, model, parent, *, v4_mq_retry=False, v4_fd_retry=False):
    """从实测通过的运行目录派生单段计划，保持内存池和 Worker 输入原样。"""
    chosen = json.loads((source/'extreme-config-lock.json').read_bytes())
    result = Path(parent['path'])
    main = json.loads(result.read_bytes())
    handoff = result.parent/'gpu-admission.json'
    admission = json.loads(handoff.read_bytes())['v7_nvme']
    proof = Path(admission['path'])
    if (parent['passed'] is not True or parent['sha256'] != digest(result)
            or main['run_id'] != parent['run_id'] or main['extreme_tier'] != chosen
            or main['extreme_lock_sha256'] != digest(source/'extreme-config-lock.json')
            or digest(proof) != admission['sha256']
            or json.loads(proof.read_bytes())['runtime_sha256'] != digest(source/'SHA256SUMS')):
        raise ValueError('single cold start must derive from its accepted main round')
    shutil.copytree(source, dest, ignore=shutil.ignore_patterns('__pycache__'))
    matrix_file = dest/'configs/formal-matrix.json'
    matrix = json.loads(matrix_file.read_bytes())
    matrix['sequences']['EXT'] = [model]
    write(matrix_file, matrix)
    chosen.update(cold_start_model=model, main_run_id=parent['run_id'], matrix_sha256=digest(matrix_file))
    if v4_mq_retry:
        if model != 'D':
            raise ValueError('the MQ timeout retry applies only to V4')
        chosen['v4_mq_timeout_s'] = 480
        # 独立首启只改实际启动的 SafeTensors Worker，Store 备选计划继续走原校验。
        edit(dest/'v6_plan.py', [
            ('return bind_b2_config(result, config_lock, config_lock_sha256)',
             'result = bind_b2_config(result, config_lock, config_lock_sha256)'),
            ('return bind_b1_config(result, config_lock, config_lock_sha256, b2_receipts)\n    return result',
             'result = bind_b1_config(result, config_lock, config_lock_sha256, b2_receipts)\n'
             '    if role == "P":\n'
             '        engine = result["workers"]["D"]["engine"]\n'
             '        connectors = engine["kv_transfer_config"]["kv_connector_extra_config"]["connectors"]\n'
             '        client, = (entry for entry in connectors if entry["kv_connector"] == "LMCacheMPConnector")\n'
             '        extra = client["kv_connector_extra_config"]\n'
             '        if extra.get("lmcache.mp.mq_timeout", 300) != 300:\n'
             '            raise ValueError("expected the current V4 300-second MQ timeout")\n'
             '        extra["lmcache.mp.mq_timeout"] = chosen["v4_mq_timeout_s"]\n'
             '    return result'),
        ])
    if v4_fd_retry:
        if model != 'D' or v4_mq_retry:
            raise ValueError('isolate the V4 FD timeout from the MQ timeout')
        workers = json.loads((source/'s1-workers.json').read_bytes())
        mount, = (item for item in workers['P']['D']['mounts_ro'] if item['target']=='/pd-v4-prefill')
        original = Path(mount['source'])/'v4_sleep_transport.py'
        overlay = dest/original.name
        shutil.copyfile(original, overlay)
        edit(overlay, [
            ('IO_TIMEOUT = 2.0', 'IO_TIMEOUT = 15.0'),
            ("            _send_fds(os.environ['V4_SLEEP_FD_SOCKET'], payload)",
             "            try:\n"
             "                _send_fds(os.environ['V4_SLEEP_FD_SOCKET'], payload)\n"
             "            except TimeoutError as error:\n"
             "                raise RuntimeError(f'V4 FD socket ACK timed out after {IO_TIMEOUT}s') from error"),
        ])
        chosen['v4_fd_retry'] = dict(timeout_s=15, original_sha256=digest(original), overlay_sha256=digest(overlay))
        edit(dest/'v6_plan.py', [
            ('return bind_b2_config(result, config_lock, config_lock_sha256)',
             'result = bind_b2_config(result, config_lock, config_lock_sha256)'),
            ('return bind_b1_config(result, config_lock, config_lock_sha256, b2_receipts)\n    return result',
             'result = bind_b1_config(result, config_lock, config_lock_sha256, b2_receipts)\n'
             '    if role == "P":\n'
             '        transport = BASE/"v4_sleep_transport.py"\n'
             '        if digest(transport) != chosen["v4_fd_retry"]["overlay_sha256"]:\n'
             '            raise ValueError("V4 FD transport changed after CPU preflight")\n'
             '        result["workers"]["D"]["mounts_ro"].append(dict(\n'
             '            source=str(transport), target="/pd-v4-prefill/v4_sleep_transport.py"))\n'
             '    return result'),
        ])
    if chosen['group']=='02':
        chosen['store_cleanup_grace_s'] = 210
    write(dest/'extreme-config-lock.json', chosen)
    nvme = dest/'nvme-config-lock.json'
    write(nvme, json.loads(nvme.read_bytes()) | {'matrix_sha256': chosen['matrix_sha256'],
                                               'worker_inputs_sha256': chosen['worker_inputs_sha256'],
                                               'extreme_lock_sha256': digest(dest/'extreme-config-lock.json')})
    phase = dest/'v7_phase_a.py'
    replacements = [
        (f'"EXT": "{SEQUENCE}"', f'"EXT": "{model}"'),
        ('set(plan["workers"]) != set("KGD")', f'set(plan["workers"]) != {{{model!r}}}'),
        ('selected = json.loads(source.read_bytes())[role]',
         f'selected = {{{model!r}: json.loads(source.read_bytes())[role][{model!r}]}}'),
    ]
    if chosen['baseline']=='B1':
        replacements.extend([
            ('set(plan["store_workers"]) != set("KGD")', f'set(plan["store_workers"]) != {{{model!r}}}'),
            ('first_loads=3, switches=len(codes) - 1, host_returns=len(codes) - 3',
             'first_loads=1, switches=len(codes) - 1, host_returns=0'),
        ])
    else:
        replacements.extend([
            ('len(segments) != 7 or result["expected_segments"] != 7',
             'len(segments) != 1 or result["expected_segments"] != 1'),
            ('segments=7, first_loads=3, switches=6, host_returns=4, remote_zero_compute=7',
             'segments=1, first_loads=1, switches=0, host_returns=0, remote_zero_compute=1'),
        ])
    edit(phase, replacements)
    if chosen.get('store_cleanup_grace_s'):
        # 853 GiB 档的两端 Store 首次退出超过 30 秒，沿用 MAX-STORE 验证过的宽限。
        edit(dest/'v6_sidecars.py', [
            ("docker(['stop', '-t', '30', cid], env, timeout=45)",
             "grace = 210 if service == 'store' else 30\n"
             "        docker(['stop', '-t', str(grace), cid], env, timeout=grace+30)"),
        ])
        edit(dest/'v6_round.py', [
            ('sidecar_stop_timeout=210 if b1 else 70','sidecar_stop_timeout=390 if b1 else 70'),
            ("if any(not a.get('ok') for a in sides.values()) or any(not a.get('ok') or a.get('receipt',{}).get('exit_code',0)!=0",
             "if any(not a.get('ok') or any(s.get('exit_code',0) != 0 for s in a.get('services',{}).values())\n"
             "                   for a in sides.values()) or any(not a.get('ok') or a.get('receipt',{}).get('exit_code',0)!=0"),
        ])
    shutil.copyfile(Path(__file__).with_name('accept_extreme.py'), dest/'accept_extreme.py')
    changed = {'configs/formal-matrix.json', 'extreme-config-lock.json', 'nvme-config-lock.json',
               'v7_phase_a.py', 'accept_extreme.py', 'v6_plan.py', 'v6_sidecars.py', 'v6_round.py'}
    repin(dest/'SHA256SUMS', dest, lambda name: name in changed)
    if v4_fd_retry:
        with (dest/'SHA256SUMS').open('ab') as manifest:
            manifest.write(f'{digest(overlay)}  {overlay.name}\n'.encode())


def main():
    parser = ArgumentParser(description=__doc__)
    parser.add_argument('source', type=Path)
    parser.add_argument('output', type=Path)
    parser.add_argument('--group', choices=TIERS)
    parser.add_argument('--adjustments', type=Path)
    parser.add_argument('--cold-model', choices=('G','D'))
    parser.add_argument('--main-receipt', type=Path)
    recovery = parser.add_mutually_exclusive_group()
    recovery.add_argument('--v4-mq-retry', action='store_true')
    recovery.add_argument('--v4-fd-retry', action='store_true')
    args = parser.parse_args()
    if digest(Path(__file__).with_name('EXTREME-TIERS-SPEC.md')) != SPEC_SHA256:
        raise ValueError('EXT specification SHA-256 differs')
    if args.cold_model:
        if not args.main_receipt or args.adjustments or args.group:
            parser.error('single cold start requires --main-receipt and the accepted runtime directory')
        stage_cold(args.source, args.output, args.cold_model, json.loads(args.main_receipt.read_bytes()),
                   v4_mq_retry=args.v4_mq_retry, v4_fd_retry=args.v4_fd_retry)
        return
    if args.v4_mq_retry or args.v4_fd_retry:
        parser.error('V4 retry options require a V4 single cold start')
    if args.adjustments and not args.group:
        parser.error('--adjustments requires one --group')
    for group in (args.group,) if args.group else TIERS:
        chosen = tier(group, json.loads(args.adjustments.read_bytes()) if args.adjustments else ())
        stage(args.source/chosen['baseline'], args.output/group, chosen)


if __name__ == '__main__':
    main()
