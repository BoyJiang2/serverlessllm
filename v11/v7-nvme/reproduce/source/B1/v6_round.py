"""Run one v6 minimal closure or seven-segment sequence from the P controller."""
from argparse import ArgumentParser
from base64 import b64decode
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import fcntl
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import secrets
from select import select
import shlex
import signal
import socket
import subprocess
import time
from urllib.error import HTTPError, URLError

from cache_admission import pair_admissions
from pd_router import DIRECT, forward
from phase1b_verify_lmcache import window
from phase1c_peer import peer_call
from phase1c_probe import capture_vram
from v6_local_worker import docker_env, gated, plan, preflight, save
from v6_plan import BASE, IP, LOCAL, NODES, RUN, module, read
from v6_probe import probe, probe_request, snapshot
from v7_gsm8k import FIXTURE_SHA256, fixed50_request, recompute_archive, suite_location
from v7_phase_a import CONCURRENCY_RE, CONTEXT_RE, EAGLE_RE, GRAPH_RE, PARSERS_RE, PREFIX_RE, PROBES
from v7_phase_a import (B1_PLAN_RE, B2_CLOSURE_RE, GSM8K_REFERENCE_SHA256, LONG_FIXTURE_SHA256, LONG_RAW_FILES,
                        b2_gsm8k_from_lock, b2_gsm8k_limits_from_lock, formal_worker_options, read_b1_production_closure,
                        locked_b2_sequence, require_formal_b2_closure, verify_b2_production_quality,
                        verify_formal_b1_result, verify_formal_b2_result)
from v7_prepare import long_request
from v7_request_probe import probe_concurrency, probe_kimi_parsers, probe_kimi_speculation
from verify_prefix_return import persist_prefill_window, verify as verify_prefix_return
from v6_switch import activate, activate_store, initialize_route, switch_metrics

ROLES = ('P','D')
MODEL_LABEL = {'K':'kimi','G':'glm53','D':'v4'}
SSH = ['ssh','-T','-o','BatchMode=yes','-o','StrictHostKeyChecking=yes','-o','ConnectTimeout=8',
       '-o','ServerAliveInterval=8','-o','ServerAliveCountMax=2',IP['D']]
SECOND = 10**9
ROUTER_PORT = 25080
ROUTER = f'http://127.0.0.1:{ROUTER_PORT}'


def cmd(role, argv):
    return list(map(str,argv)) if role=='P' else SSH+[shlex.join(map(str,argv))]


def both(function):
    with ThreadPoolExecutor(max_workers=2) as threads:
        jobs = {role:threads.submit(function,role) for role in ROLES}
        result = {}
        for role, job in jobs.items():
            try:
                result[role] = job.result()
            except Exception as e:
                result[role] = dict(ok=False,error=f'{type(e).__name__}: {e}')
    return result


def insist(rows):
    if set(rows)!=set(ROLES) or any(rows[r].get('ok') is not True for r in ROLES):
        raise ValueError(f'P/D operation failed or omitted a role: {rows}')
    return rows


def sample_decode_clock(deadline):
    source = 'import sys,time; print("ready"); sys.stdin.readline(); print(time.monotonic_ns())'
    argv = cmd('D', ['python3', '-Iuc', source])
    for attempt in range(2):
        with subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE) as process:
            try:
                if (not select([process.stdout], [], [], min(20, remaining(deadline)))[0]
                        or process.stdout.readline() != b'ready\n'):
                    raise TimeoutError('Decode clock channel did not become ready')
                # 连接和启动解释器在计时前完成，只记录已经建连的往返。
                before = time.monotonic_ns()
                process.stdin.write(b'\n')
                process.stdin.flush()
                if not select([process.stdout], [], [], min(3, remaining(deadline)))[0]:
                    raise TimeoutError('Decode clock ping did not return')
                row = process.stdout.readline()
                after = time.monotonic_ns()
                if not row:
                    raise OSError('Decode clock channel closed before its reply')
                return dict(p_before_ns=before, p_after_ns=after, d_ns=int(row), attempts=attempt + 1)
            except OSError:
                if attempt:
                    raise
            finally:
                if process.poll() is None:
                    process.kill()


def remaining(deadline):
    seconds = (deadline-time.monotonic_ns())/SECOND
    if seconds <= 0:
        raise TimeoutError('v6 controller deadline')
    return seconds


def b2_wall_metrics(activation, observed):
    timing=switch_metrics(activation,observed)
    # 旧 GPU 的回收门禁仍属切换成本，原始等待单列，未经证明的人为等待不得扣除。
    timing['old_gpu_release_gate_s']=timing['release_wait_s']
    timing['release_wait_s']=0
    timing['net_s']=timing['total_s']
    return timing


def store_release_attribution(path, gate_seconds):
    polls = read(path)['polls']
    spans = []
    active = []
    for probe in polls:
        if probe['old_lmcache_registration']:
            active.append(probe['begin_ns'])
        elif active:
            spans.append([active[0],active[-1]])
            active = []
    if active:
        raise ValueError('Store release gate lacks the terminal post-cleanup witness')
    necessary = sum(end-begin for begin,end in spans)/SECOND
    if not 0 <= necessary <= gate_seconds:
        raise ValueError('Store release evidence is outside the measured switch gate')
    return dict(human_observation_s=0,necessary_recovery_observed_s=necessary,
                remaining_unattributed_s=gate_seconds-necessary,recovery_witness_windows_ns=spans)


def routes_for(plans):
    p,d = (plans[r] for r in ROLES)
    fields=('protocol','baseline','run_id','sequence','closure_model','matrix_sha256','steps','weight_store_gib')
    if (any(p[k]!=d[k] for k in fields) or (p['host_kv_gib'],d['host_kv_gib'])!=(813,0)
            or p.get('v7_config_lock_sha256')!=d.get('v7_config_lock_sha256')):
        raise ValueError('P/D plans refer to different frozen inputs')
    if p['workers'].keys()!=d['workers'].keys():
        raise ValueError('P/D models differ')
    routes, ids = {}, {}
    for model in p['workers']:
        a,b = (plans[r]['workers'][model] for r in ROLES)
        en = [s['engine'] for s in (a,b)]
        if (a['checkpoint_identity']!=b['checkpoint_identity'] or a['image_id']!=b['image_id']
                or en[0]['served_model_name']!=en[1]['served_model_name']):
            raise ValueError(f'P/D worker identity differs for {model}')
        ids[model]={r:e['kv_transfer_config']['engine_id'] for r,e in zip(ROLES,en)}
        routes[model] = {k:f'http://{e["host"]}:{e["port"]}' for k,e in zip(('prefill','decode'),en)}
        routes[model].update(served_model_name=en[0]['served_model_name'][0],prefill_engine_id=ids[model]['P'])
    return routes,ids


def request_route(rows, observed, activation, expected_prefill):
    request_id=observed['request_id']
    data=[r for r in rows if r.get('request_id')==request_id]
    if [r['event'] for r in data]!=['router_request','prefill_transfer_ready','decode_response']:
        raise ValueError('router did not capture one ordered P->D request')
    sent,requested,returned=data
    if (not observed['request_monotonic_ns']<=sent['monotonic_ns']<=observed['response_monotonic_ns']
            or not sent['wall_ns']<=requested['wall_ns']<=returned['wall_ns']
            or requested['remote_engine_id']!=expected_prefill or requested['remote_epoch']!=activation['epoch']
            or returned['decode_response_id']!=observed['response_id']):
        raise ValueError('request, route epoch, or response identity differs')
    engine_request_id=requested['remote_request_id']
    window((request_id,engine_request_id,observed['request_monotonic_ns'],observed['response_monotonic_ns']))
    return engine_request_id, data


def decode_reads(log, remote_engine, request_id, native_request_id, *, require_glm_proof=False):
    rank_pattern = (
        r'Worker_TP(\d+)[^\n]*Remote agent ' + re.escape(remote_engine) +
        r' available, calling _read_blocks on remote rank (\d+) with remote block size (\d+) for req (\S+)'
    )
    # 某些原生版本在 D 端额外追加 prompt 序号。
    own = re.compile(rf'cmpl-{re.escape(request_id)}(?:-0(?:-[0-9a-f]{{8}})?)?')
    rows = [(int(local),int(peer),int(block),rid) for local,peer,block,rid in re.findall(rank_pattern,log)
            if rid in (request_id,native_request_id) or own.fullmatch(rid)]
    if {(a,b) for a,b,_,_ in rows}!={(i,i) for i in range(8)} or len(rows)!=8 or min(r[2] for r in rows)<=0:
        raise ValueError('native D logs did not identify one READ per matching TP rank')
    receipts=[dict(local_rank=a,remote_rank=b,logical_block_size=block,request_id=rid) for a,b,block,rid in rows]
    if require_glm_proof:
        completed={}
        for rank, raw in re.findall(r'Worker_TP(\d+)[^\n]*GLM53_READ_DONE (\{[^\n]*\})',log):
            proof=json.loads(raw)
            key=(int(rank),proof['request_id'])
            if key in completed:
                raise ValueError('duplicate GLM-5.3 READ completion for a TP rank')
            completed[key]=proof
        keys={(row['local_rank'],row['request_id']) for row in receipts}
        if set(completed)!=keys:
            raise ValueError('GLM-5.3 READ completion evidence is missing or mismatched across TP8')
        expected={'SPARSE':(78,41984),'INDEXER':(21,8448)}
        for row in receipts:
            proof=completed[row['local_rank'],row['request_id']]
            domains=proof['domains']
            if (proof['remote_engine']!=remote_engine or proof['local_rank']!=row['local_rank']
                    or proof['remote_rank']!=row['remote_rank'] or set(domains)!=set(expected)):
                raise ValueError('GLM-5.3 READ completion has incorrect peer or KV roles')
            for role,(regions,length) in expected.items():
                item=domains[role]
                if (item['regions']!=regions or item['descriptors']<regions
                        or item['bytes']!=item['descriptors']*length):
                    raise ValueError(f'GLM-5.3 READ did not complete all {role} regions')
            if (not 0 < proof['native_descriptors'] <= proof['descriptors']
                    or any(proof[key]!=sum(item[key] for item in domains.values()) for key in ('descriptors','bytes'))):
                raise ValueError('GLM-5.3 READ completion totals do not match both KV roles')
            row['completed_read']=proof
    return receipts


def stage_timing(directory, action):
    result={}
    if action=='wake_checkpoint_same_worker':
        for role in ROLES:
            ack=read(directory/'target'/f'restore-{role}.json')['receipt']
            fields=('weight_map_ns','reload_begin_ns','kv_map_ns','kv_ready_ns')
            ns=[ack[k] for k in fields]
            if not ack['started_ns']<=ns[0]<=ns[1]<=ns[2]<=ns[3]<=ack['finished_ns']:
                raise ValueError(f'{role} restore markers lie outside its local monotonic window')
            result[role]=dict(weights_s=(ns[2]-ns[0])/SECOND,checkpoint_reload_s=(ns[2]-ns[1])/SECOND,
                              gpu_kv_alloc_s=(ns[3]-ns[2])/SECOND,gpu_memory_probe_s=None)
    else:
        raw=read(directory/'target-start.json')
        for role in ROLES:
            ack=raw[role]['receipt']
            timeline=ack.get('cold_timing')
            result[role]=dict(worker_start_to_ready_s=(ack['finished_ns']-ack['started_ns'])/SECOND,
                              weights_s=None,checkpoint_reload_s=None,gpu_kv_alloc_s=None,
                              gpu_memory_probe_s=None,gpu_memory_probe_rank_max_s=None,
                              gpu_memory_probe_mode=ack.get('gpu_memory_probe_mode'),
                              gpu_memory_probe_error=ack.get('gpu_memory_probe_error'))
            profile=ack.get('gpu_memory_probe')
            if profile is not None:
                phase=profile['phases']['gpu_memory_probe']
                hashes=ack['gpu_memory_probe_sha256']
                if (profile['engine_id']!=ack['engine_id']
                        or not ack['started_ns']<=phase['begin_ns']<=phase['end_ns']<=ack['finished_ns']
                        or set(hashes)!={f'rank-{n}.jsonl' for n in range(8)}
                        or any(not re.fullmatch('[a-f0-9]{64}',sha) for sha in hashes.values())):
                    raise ValueError(f'{role} GPU memory probe lacks bound eight-rank begin/end evidence')
                result[role].update(gpu_memory_probe_s=phase['elapsed_s'],
                                    gpu_memory_probe_rank_max_s=phase['rank_max_s'])
            if timeline is not None:
                weight,kv=(timeline['phases'][p] for p in ('weights','gpu_kv_alloc'))
                if (timeline['engine_id']!=ack['engine_id']
                        or not ack['started_ns']<=weight['begin_ns']<=weight['end_ns']
                        <=kv['begin_ns']<=kv['end_ns']<=ack['finished_ns']):
                    raise ValueError(f'{role} cold timing is outside this engine startup')
                files = ack['cold_timing_sha256']
                if set(files)!={f'rank-{n}.jsonl' for n in range(8)} or any(
                    not re.fullmatch('[0-9a-f]{64}',sha) for sha in files.values()
                ):
                    raise ValueError(f'{role} cold timing lacks eight raw rank digest entries')
                result[role].update(weights_s=weight['elapsed_s'],gpu_kv_alloc_s=kv['elapsed_s'],
                                    weights_rank_max_s=weight['rank_max_s'],gpu_kv_alloc_rank_max_s=kv['rank_max_s'])
    return result


class Round:
    def __init__(self, root, plans, deadline, closure, sequence):
        self.root=root
        self.roots={r:LOCAL[r]/'runs'/root.name for r in ROLES}
        self.routes,self.ids=routes_for(plans)
        self.plan=plans['P']
        self.plans=plans
        self.b1_formal=B1_PLAN_RE.fullmatch(root.name)
        self.formal=bool(self.b1_formal or locked_b2_sequence(root.name))
        self.production_reference=None
        self.production_thresholds={}
        self.production_fixtures={}
        self.production_gsm8k=None
        self.production_models={}
        self.deadline=deadline
        self.closure=closure
        self.sequence=sequence
        self.epochs={}
        self.worker_steps={}
        self.lock=root/'router.lock'
        self.router_log=root/'router.log'
        self.lmcache_cid=None
        self.interstage_baseline=None
        self.active_snapshot=None
        self.check_memory=lambda:None

    def action(self, role, args, output, timeout):
        try:
            raw=subprocess.run(cmd(role,args),text=True,capture_output=True,timeout=timeout)
        except subprocess.TimeoutExpired as error:
            for name in ('stdout','stderr'):
                data=getattr(error,name) or b''
                output.with_suffix('.'+name).write_text(data.decode(errors='replace') if isinstance(data,bytes)
                                                         else data)
            return dict(ok=False,error='command deadline',stdout=str(output.with_suffix('.stdout')),
                        stderr=str(output.with_suffix('.stderr')))
        output.with_suffix('.stdout').write_text(raw.stdout)
        output.with_suffix('.stderr').write_text(raw.stderr)
        if raw.returncode:
            return dict(ok=False,returncode=raw.returncode,stdout=str(output.with_suffix('.stdout')),
                        stderr=str(output.with_suffix('.stderr')))
        try:
            return json.loads(raw.stdout)
        except (ValueError,TypeError):
            return dict(ok=False,error='expected JSON receipt',stdout=str(output.with_suffix('.stdout')))

    def worker(self, role, verb, model, index, step, timeout, options=()):
        return self.action(role,[
            'python3','-B',BASE/'v6_local_worker.py',verb,self.root.name,self.sequence,
            '--model',model,'--step',str(index),*(['--closure-model',self.closure] if self.closure else []),*options
        ],step/f'{verb}-{role}',timeout)

    def cold(self, model, index, step):
        self.check_memory()
        label=MODEL_LABEL[model]
        def admit(role):
            # 传剩余秒数到节点，用该节点的单调时钟建立截止点。
            argv=['python3','-B',BASE/'cache_admission.py','cold',label,'--protocol','v6',
                  '--run-id',self.root.name,'--step',str(index+1)]
            script=("import os,sys,time; os.execv(sys.executable,sys.argv[1:-1]+"
                    "['--deadline-monotonic-ns',str(time.monotonic_ns()+int(float(sys.argv[-1])*1e9))])")
            seconds=remaining(self.deadline)
            raw=self.action(role,['python3','-B','-c',script,*argv,seconds],step/f'cold-{role}',seconds)
            return dict(ok=bool(raw.get('condition')=='cold'),receipt=raw)
        insist(both(admit))
        paths={r:self.roots[r]/f'cold-{index+1:02d}-{label}-{r}' for r in ROLES}
        fetched=step/'cold-raw-D'
        fetched.mkdir()
        filenames = ('admission.json','requested-preparation.json','summary.json')
        script = ('import base64,json,sys; from pathlib import Path; root=Path(sys.argv[1]); '
                  'print(json.dumps({name:base64.b64encode((root/name).read_bytes()).decode() for name in sys.argv[2:]}))')
        argv = cmd('D', ['python3','-Ic',script,paths['D'],*filenames])
        # 合并回执读回，网络超时只重试该只读步骤，原始 JSON 字节不变。
        try:
            raw = subprocess.check_output(argv, timeout=min(30, remaining(self.deadline)))
        except (subprocess.TimeoutExpired, subprocess.CalledProcessError) as error:
            if isinstance(error, subprocess.CalledProcessError) and error.returncode != 255:
                raise
            save(step/'cold-readback-retry.json', dict(error=f'{type(error).__name__}: {error}'))
            raw = subprocess.check_output(argv, timeout=min(30, remaining(self.deadline)))
        payload = json.loads(raw)
        if set(payload) != set(filenames):
            raise ValueError('incomplete cold-page receipt bundle')
        for filename in filenames:
            (fetched/filename).write_bytes(b64decode(payload[filename], validate=True))
        receipt=pair_admissions(paths['P'],fetched)
        if (receipt['condition'],receipt['P']['run_id'],receipt['P']['segment'])!=('cold',self.root.name,index+1):
            raise ValueError('cold-page evidence is not from this segment')
        save(step/'cold-admission.json',receipt)

    def endpoint(self, model, role, action, epoch, options, seconds):
        self.check_memory()
        sockets=[self.roots[r]/model/'control/engine.sock' for r in ROLES]
        return peer_call(*sockets,role,action,epoch,options,seconds)

    def start(self, model, index, step, mode, seconds):
        if mode=='safetensors':
            self.cold(model,index,step)
        self.check_memory()
        self.worker_steps[model]=index  # 部分启动后仍可按本轮身份清理。
        return both(lambda r:self.worker(r,'start',model,index,step,min(seconds,remaining(self.deadline)),
                                         ['--mode',mode]))

    def stop(self, model, step, seconds, *, optional=False):
        index=self.worker_steps[model]
        rows=both(lambda r:self.worker(r,'stop',model,index,step,seconds,['--if-present'] if optional else []))
        if all(row.get('ok') is True for row in rows.values()):
            self.worker_steps.pop(model)
        return rows

    def qualify(self, code, index, step, activation, expect_hit, qualifier, *, long_input=None):
        self.check_memory()
        target=self.routes[code]
        request_id=f'{self.root.name}-{index:02d}-{code}'
        if long_input is not None:
            request_id += '-long'
        trace_from=int(time.time())-2
        prefix_return = expect_hit and (self.formal or PREFIX_RE.fullmatch(self.root.name))
        graph = GRAPH_RE.fullmatch(self.root.name)
        if prefix_return:
            def scrape_prefill():
                begun = time.monotonic_ns()
                data = snapshot(target['prefill'], self.deadline)
                return begun, time.monotonic_ns(), data

            before = scrape_prefill()
        if graph:
            d_clock = [sample_decode_clock(self.deadline)]
        observed=probe(code,ROUTER,target['decode'],target['served_model_name'],request_id,step/'probe',self.deadline,
                       long_input=long_input,require_no_compute=self.formal)
        if prefix_return:
            after = scrape_prefill()
        if graph:
            d_clock.append(sample_decode_clock(self.deadline))
            save(step/'v7-decode-clock.json', d_clock)
        self.check_memory()
        rows=[json.loads(line) for line in self.router_log.read_text().splitlines()
              if line.startswith('{')]
        native_id,route=request_route(rows,observed,activation,self.ids[code]['P'])
        save(step/'request-route.json',route)
        if self.formal:
            begun,ended=observed['decode_metrics_window_ns']
            routed=[row['request_id'] for row in rows if row['event']=='router_request'
                    and begun<=row['monotonic_ns']<=ended]
            if routed!=[request_id]:
                raise ValueError('Decode metrics window did not isolate the formal KV request')
        if prefix_return:
            # P 端前缀计数仅归属该次独占请求，后续与 H2D 和 NIXL 证据关联。
            persist_prefill_window(step/'probe', observed, rows, before, after)
        traced=self.worker('D','trace',code,self.worker_steps[code],step,min(25,remaining(self.deadline)),
                           ['--since',str(trace_from),'--request-id',request_id,'--native-request-id',native_id])
        if traced.get('ok') is not True:
            raise ValueError(f'D native READ evidence failed for {request_id}')
        if self.formal or code=='G':
            (step/'decode-read-native.log').write_text(traced['log'])
        receipt=decode_reads(traced['log'],self.ids[code]['P'],request_id,native_id,
                             require_glm_proof=code=='G')
        save(step/'decode-read-ranks.json',receipt)
        if long_input is not None:
            request_s = (observed['response_monotonic_ns']-observed['request_monotonic_ns'])/SECOND
            long_result=dict(passed=True, configured_max_model_len=long_input[1],
                 prompt_tokens=len(long_input[0]['input_tokens']), request_id=request_id, gold=observed['gold'],
                 request_s=request_s, rank_count=len(receipt), transfer=observed['transfer_metrics_delta'])
            if self.formal:
                long_result['raw_sha256']={name:sha256((step/name).read_bytes()).hexdigest()
                                           for name in sorted(LONG_RAW_FILES)}
            save(step/'v7-long-context.json',long_result)
            return None, observed['gold'], None
        host=qualifier(self.root/'lmcache',code,observed,native_id,expect_hit,self.deadline)
        save(step/'host-kv.json',host)
        prefix_witness = None
        if prefix_return:
            prefix_witness = verify_prefix_return(step)
            save(step/'v7-prefix-return.json', prefix_witness)
        if graph:
            graph_module = module('v7_graph_trace', BASE/'v7-stage-a/overlays/v7_graph_trace.py')
            # 原始轨迹留在 D。读取同一 Worker 的八份日志，并用双机时钟采样界定请求窗。
            d_root = self.roots['D']/code/'output'/f'{self.worker_steps[code]:02d}'
            paths = [d_root/f'v7-graph-rank-{rank}.jsonl' for rank in range(8)]
            source = ('import json,sys; from pathlib import Path; paths=list(map(Path,sys.argv[1:])); '
                      'assert all(p.stat().st_size <= 4*1024**2 for p in paths); '
                      'print(json.dumps([p.read_text() for p in paths]))')
            argv = cmd('D', ['python3','-Ic',source,*paths])
            try:
                raw = subprocess.check_output(argv, timeout=min(30, remaining(self.deadline)))
            except (subprocess.TimeoutExpired, subprocess.CalledProcessError) as error:
                if isinstance(error, subprocess.CalledProcessError) and error.returncode != 255:
                    raise
                save(step/'v7-graph-readback-retry.json', dict(error=f'{type(error).__name__}: {error}'))
                raw = subprocess.check_output(argv, timeout=min(30, remaining(self.deadline)))
            raw = json.loads(raw)
            traces = {rank: [json.loads(line) for line in log.splitlines()] for rank, log in enumerate(raw)}
            witness = graph_module.verify_request(route, traces, d_clock)
            save(step/'v7-graph-replay.json', witness | {'raw_decode_paths': list(map(str, paths))})
            if witness['passed'] is not True:
                raise ValueError('Decode graph replay evidence is missing for one or more TP ranks')
        proof = None
        if self.formal:
            transfer = observed['transfer_metrics_delta']
            proof = dict(request_id=request_id,native_request_id=native_id,response_id=observed['response_id'],
                         decode_read_ranks=sorted(row['local_rank'] for row in receipt),rdma_bytes=transfer['rdma_bytes'],
                         d_external_tokens=transfer['external_tokens'],d_local_cache_tokens=transfer['local_cache_tokens'],
                         d_computed_tokens=transfer['computed_tokens'],host_hit_tokens=host['host_hit_tokens'],
                         host_direction=host['direction'],host_copy_ranks=host['devices'],host_bytes=host['total_bytes'],
                         p_local_cache_tokens=prefix_witness['p_local_cache_tokens'] if prefix_witness else None)
        timing_fn=b2_wall_metrics if self.formal else switch_metrics
        return timing_fn(activation,observed),observed['gold'],proof

    def wait_old_memory(self, step, seconds):
        b2=self.plan['baseline']=='B2'
        expected=self.active_snapshot if b2 else self.interstage_baseline
        if expected is None:
            raise ValueError('no reference snapshot for interstage GPU release')
        end=time.monotonic_ns()+int(seconds*SECOND)
        point=0
        polls=[]
        while True:
            self.check_memory()
            begun=time.monotonic_ns()
            current=capture_vram(step,f'old-release-{point}',end)
            release=True
            for role in ROLES:
                before=expected[role]['memory_used_mib']
                after=current[role]['memory_used_mib']
                if before.keys()!=after.keys():
                    raise ValueError('GPU identity changed during release observation')
                if b2:
                    release &= all(after[k]<before[k] for k in before)
            ownership = {}
            if not b2:
                from v6_sidecars import released_store_workers

                argv = ['python3','-B',BASE/'v6_sidecars.py','release-inventory',self.root.name,self.sequence]
                ownership = both(lambda role:self.action(role,argv,step/f'old-compute-{point}-{role}',
                                                          min(15,remaining(end))))
                release = released_store_workers(ownership,self.root.name,
                    {role:set(expected[role]['memory_used_mib']) for role in ROLES})
                old=ownership['P']
                status=old.get('lmcache') or {}
                still_registered=(not release and old.get('ok') is True and old.get('run_id')==self.root.name
                                  and status.get('is_healthy') is True and bool(status['registered_gpu_ids']))
                polls.append(dict(begin_ns=begun,end_ns=time.monotonic_ns(),old_lmcache_registration=still_registered))
            if release:
                data = dict(status='pass',comparison='less_than_active' if b2 else 'owned_sidecars_only',
                            reference=expected,observed=current)
                if not b2:
                    data['ownership'] = ownership
                    data['polls'] = polls
                save(step/'interstage-release.json',data)
                return
            point+=1
            time.sleep(min(1,remaining(end)))

    def probe_namespace(self, model, tokens, expect_hit, step):
        from v6_kv_evidence import qualify_namespace

        env,_=docker_env('P')
        namespace=self.routes[model]['served_model_name']
        started=time.monotonic_ns()
        result=subprocess.run(['docker','exec','-i',self.lmcache_cid,'/usr/bin/python3','-B',
                               '/joint/b2_namespace_lookup.py'],env=env,
                               input=json.dumps(dict(port=18555,namespace=namespace,tokens=tokens)),
                               text=True,capture_output=True,timeout=min(50,remaining(self.deadline)))
        (step/f'namespace-{model}.stdout').write_text(result.stdout)
        (step/f'namespace-{model}.stderr').write_text(result.stderr)
        result.check_returncode()
        return qualify_namespace(self.root/'lmcache',json.loads(result.stdout),namespace,tokens,
                                 expect_hit,started,self.deadline)

    def rows(self, qualify_host_kv):
        seen=set()
        for row in self.plan['steps']:
            index,model=row['step'],row['model']
            step=self.root/f'{index:02d}-{model}'
            step.mkdir()
            raw=step/'transition'
            old=row['old_model']
            switching=old is not None and old!=model
            if switching:
                # Sleep/stop 注销旧布局，正对照必须在原 Worker 仍注册时完成。
                old_prompt,_=probe_request(old,self.routes[old]['served_model_name'])
                tokens=old_prompt['prompt'][:512]
                previous=self.probe_namespace(old,tokens,True,step)
            if self.plan['baseline']=='B2':
                activation=activate(self.lock,raw,model,self.ids,self.epochs,self.endpoint,
                                    lambda c,s:self.start(c,index,step,'safetensors',s),self.deadline,
                                    after_sleep=lambda c,s:self.wait_old_memory(step,s))
            else:
                activation=activate_store(
                    self.lock,raw,model,self.ids,
                    lambda c,m,s:self.start(c,index,step,'safetensors' if m=='load_safetensors_cold' else 'store',s),
                    lambda c,s:self.stop(c,step,s),self.deadline,
                    cold_first=not self.closure and not (self.b1_formal and self.b1_formal[1]=='CLOSURE'),
                    after_stop=lambda c,s:self.wait_old_memory(step,s))
            if activation['mode']!=row['action']:
                raise ValueError('recorded worker lifecycle differs from the frozen step')
            timing,gold,proof=self.qualify(model,index,step,activation,model in seen,qualify_host_kv)
            if index == 0 and PARSERS_RE.fullmatch(self.root.name):
                probe_kimi_parsers(forward, ROUTER, self.routes[model]['served_model_name'],
                                   self.root.name, step/'kimi-parsers', self.deadline)
            if EAGLE_RE.fullmatch(self.root.name):
                target = self.routes[model]
                body, _ = probe_request(model, target['served_model_name'])
                probe_kimi_speculation(forward, snapshot, ROUTER, target['decode'], body,
                                       f'{self.root.name}-{index:02d}-eagle', step/'eagle3', self.deadline)
            if index == 0 and CONCURRENCY_RE.fullmatch(self.root.name):
                target = self.routes[model]
                body, _ = probe_request(model, target['served_model_name'])
                engines = {role: plan['workers'][model]['engine'] for role, plan in self.plans.items()}
                caps = {role: engine['max_num_seqs'] for role, engine in engines.items()}
                model_len = min(engine['max_model_len'] for engine in engines.values())
                probe_concurrency(ROUTER, target, body, self.root.name, step/'concurrency',
                                  self.deadline, caps, model_len)
            if index == 0 and CONTEXT_RE.fullmatch(self.root.name):
                fixture, = read(BASE/'v7-stage-a'/f'{model}-long-32768.json')
                model_len = self.plan['workers'][model]['engine']['max_model_len']
                long_step = step/'long-context'
                long_step.mkdir()
                self.qualify(model,index,long_step,activation,False,qualify_host_kv,long_input=(fixture,model_len))
            if switching:
                from v6_kv_evidence import cross_model_namespace
                incoming=self.probe_namespace(model,tokens,False,step)
                if not previous['finished_ns'] <= activation['dispatch_ns'] <= activation['route_ready_ns'] <= incoming['started_ns']:
                    raise ValueError('namespace lookups do not bracket model activation')
                namespace=cross_model_namespace(previous,incoming)
                save(step/'cross-model-namespace.json',namespace)
                if self.formal:
                    proof['cross_model_zero_hit']=namespace['passed']
            seen.add(model)
            self.check_memory()
            if self.plan['baseline']=='B2' and index+1<len(self.plan['steps']):
                self.active_snapshot=capture_vram(step,'active',self.deadline)
            observed=stage_timing(raw,row['action'])
            data=dict(**row,gold=gold,timing=timing,role_stage_timing=observed,receipt=str(step))
            if self.formal:
                data['formal_evidence']=proof
            if self.b1_formal:
                acks=read(raw/'target-start.json')
                data['worker_containers']={role:acks[role]['receipt']['container_id'] for role in ROLES}
                data['store']={role:acks[role]['receipt'].get('store') for role in ROLES}
                data['release_attribution']=(store_release_attribution(step/'interstage-release.json',
                    timing['old_gpu_release_gate_s']) if switching else None)
            save(step/'segment-result.json',data)
            yield data
            if self.production_reference is not None and index<3:
                self.production_quality(model,index,step,activation,qualify_host_kv)
                self.active_snapshot=capture_vram(step,'post-qualification-active',self.deadline)

    def production_quality(self, code, index, step, activation, qualify_host_kv):
        fixture,raw,context_limit=self.production_fixtures[code]
        long_step=step/'long-context'
        long_step.mkdir()
        with (long_step/'fixture.json').open('xb') as output:
            output.write(raw)
        # 32K 与 GSM8K 使用当前活动模型，在该段短请求计时结束后单独发出。
        self.qualify(code,index,long_step,activation,False,qualify_host_kv,long_input=(fixture,context_limit))
        reference=self.production_reference[code]
        score=gsm8k(self,code,reference,self.production_thresholds[code])
        # 保留准确率和冻结对照分，完整可评分才是这一轮的质量采集门槛。
        if score['scoreable'] != 50:
            raise ValueError(f'production fixed50 GSM8K did not produce 50 scoreable responses: {code}')
        score_dir,_=suite_location(self.root,code)
        paths=dict(context=long_step/'v7-long-context.json',gsm8k=score_dir/'qualification.json')
        self.production_models[code]={kind:dict(path=path.relative_to(self.root).as_posix(),
                                               sha256=sha256(path.read_bytes()).hexdigest()) for kind,path in paths.items()}


def load_gsm8k_fixture():
    scorer=module('v6_gsm8k',BASE/'configs/fixtures/gsm8k-fixed50/score_gsm8k.py')
    if sha256(scorer.MANIFEST.read_bytes()).hexdigest() != FIXTURE_SHA256:
        raise ValueError('fixed50 manifest hash differs from the approved fixture')
    fixture=scorer.load_fixture()
    return scorer,fixture


def gsm8k(round_, code, reference, minimum_correct):
    scorer,fixture=getattr(round_,'production_gsm8k',None) or load_gsm8k_fixture()
    max_tokens=getattr(round_,'production_gsm8k_limits',{}).get(code)
    model=round_.routes[code]['served_model_name']
    out,prefix=suite_location(round_.root,code)
    out.mkdir(parents=True)
    results=[]
    for row in fixture['rows']:
        round_.check_memory()
        rid=f'{prefix}-{row["row"]:02d}'
        body=fixed50_request(scorer,fixture,row,model,max_tokens)
        save(out/f'{row["row"]:02d}-request.json',body)
        try:
            response=forward(ROUTER,fixture['request']['endpoint'],body,rid,remaining(round_.deadline))
        except HTTPError as error:
            response=dict(http_status=error.code,body=error.read().decode(errors='replace'))
        save(out/f'{row["row"]:02d}-response.json',response)
        results.append(dict(row=row['row'],row_sha256=row['row_sha256'],request_id=rid,**scorer.score(response,row)))
    result=dict(correct=sum(r['correct'] for r in results),total=len(results),rows=results)
    save(out/'result.json',result)
    verdict=recompute_archive(round_.root,scorer,reference,model=code,minimum_correct=minimum_correct,max_tokens=max_tokens)
    save(out/'qualification.json',verdict)
    return verdict


@contextmanager
def router(round_, key):
    with socket.socket(socket.AF_INET,socket.SOCK_STREAM) as port:
        port.setsockopt(socket.SOL_SOCKET,socket.SO_REUSEADDR,1)
        port.bind(('127.0.0.1',ROUTER_PORT))
    initialize_route(round_.lock)
    table=round_.root/'route-table.json'
    save(table,round_.routes)
    previous=os.environ.get('VLLM_API_KEY')
    os.environ['VLLM_API_KEY']=key
    try:
        with round_.router_log.open('x') as log:
            process=subprocess.Popen(['python3','-B',BASE/'pd_router.py','--route-table',table,
                                      '--admission-lock',round_.lock,'--port',str(ROUTER_PORT)],
                                     stdout=log,stderr=subprocess.STDOUT)
            try:
                end=time.monotonic()+8
                while time.monotonic()<end and process.poll() is None:
                    try:
                        with DIRECT.open(ROUTER+'/healthcheck',timeout=1) as response:
                            if response.status==200:
                                break
                    except URLError:
                        time.sleep(.1)
                else:
                    raise RuntimeError('v6 router did not come up')
                yield
            finally:
                if process.poll() is None:
                    process.terminate()
                returncode=process.wait(timeout=8)
                save(round_.root/'router-exit.json',dict(exited=True,pid=process.pid,returncode=returncode))
    finally:
        if previous is None:
            os.environ.pop('VLLM_API_KEY',None)
        else:
            os.environ['VLLM_API_KEY']=previous


def prepare(role, round_, admission, key):
    path=round_.roots[role]
    argv=['python3','-B','-c',(
        'import json,os,sys; from pathlib import Path; from v6_local_worker import gated,save; '
        'os.umask(0o077); root=Path(sys.argv[1]); data=json.load(sys.stdin); '
        'gated(data["admission"],root.name,sys.argv[2]); root.mkdir(); '
        'save(root/"gpu-admission.json",data["admission"]); '
        '(root/"api-key").write_text(data["key"]); print("{\\"ok\\":true}")'
    ),path,role]
    launcher=['bash','-c','cd "$1"; shift; exec "$@"','v6-prepare',BASE,*argv]
    process=subprocess.run(cmd(role,launcher),text=True,capture_output=True,timeout=15,
                           input=json.dumps(dict(admission=admission,key=key)))
    if process.returncode:
        return dict(ok=False,error=process.stderr)
    return json.loads(process.stdout)


def archive_disk_ledger(root):
    source = ('import json,sys; from v6_local_worker import docker_env; '
              'from v7_disk_ledger import ledger; env,docker_root=docker_env(sys.argv[1]); '
              'print(json.dumps(ledger([sys.stdin.buffer.read()],env)|{"docker_root":docker_root}))')

    def collect(role):
        plan_path=root/f'plan-{role}.json'
        args=['bash','-c','cd "$1"; shift; exec "$@"','v7-disk-ledger',BASE,'python3','-B','-c',source,role]
        raw=subprocess.check_output(cmd(role,args),input=plan_path.read_bytes(),timeout=60)
        evidence=json.loads(raw)
        if (evidence['role']!=role or evidence['inputs']!=[dict(run_id=root.name,plan_sha256=sha256(plan_path.read_bytes()).hexdigest())]
                or any('inspect_error' in row for row in evidence['images'])):
            raise ValueError(f'{role} disk ledger does not match the run or its installed images')
        return evidence | dict(ok=True)

    archive=insist(both(collect))
    path=root/'disk-ledger.json'
    save(path,archive)
    return dict(path=path.name,sha256=sha256(path.read_bytes()).hexdigest())


def run(run_id, sequence, closure, admission):
    from v6_kv_evidence import qualify_host_kv
    from v6_observe import start_memory, check_memory, finish_memory, release

    from sample_memory import check_b1_memory

    b1_formal = B1_PLAN_RE.fullmatch(run_id)
    locked_sequence = (('S1' if b1_formal[1]=='CLOSURE' else b1_formal[1]) if b1_formal else locked_b2_sequence(run_id))
    production = bool(B2_CLOSURE_RE.fullmatch(run_id) or b1_formal and b1_formal[1]=='CLOSURE')
    formal = locked_sequence is not None
    options, closure_sha = {}, None
    direct_s1 = admission.get('v7_b1_config' if b1_formal else 'v7_b2_config',{}).get('direct_s1') is True
    reference, reference_raw, thresholds, gsm8k_fixture = None, None, None, None
    if formal:
        if locked_sequence!=sequence or closure is not None:
            raise ValueError('formal v7 run and sequence identity differ')
        if direct_s1:
            if production:
                raise ValueError('direct S1 must be a formal S1 run')
            options=formal_worker_options(run_id,admission)
        elif production:
            options=formal_worker_options(run_id,admission)
            config=admission['v7_b1_config' if b1_formal else 'v7_b2_config']
            if {'gsm8k_reference','minimum_correct','max_tokens_by_model'} & config.keys():
                raise ValueError('production v7 reads fixed50 references and thresholds only from the configuration lock')
            reference,reference_raw,thresholds=b2_gsm8k_from_lock(options['config_lock'],options['config_lock_sha256'])
            gsm8k_limits=b2_gsm8k_limits_from_lock(options['config_lock'],options['config_lock_sha256'])
            gsm8k_fixture=load_gsm8k_fixture()
        elif b1_formal:
            options=formal_worker_options(run_id,admission)
            entry=admission['v7_b1_config']['closure']
            read_b1_production_closure(entry,options['config_lock'],options['config_lock_sha256'],options['b2_receipts'])
            closure_sha=entry['sha256']
        else:
            options,closure_sha=require_formal_b2_closure(run_id,admission)
        from v6_sidecars import start_one
        if 'register_b1_container' not in start_one.__code__.co_names:
            raise ValueError('formal v7 requires LMCache cgroup registration before container start')
    elif not any(pattern.fullmatch(run_id) for pattern in PROBES):
        raise ValueError('the isolated launcher only accepts v7 Phase A or qualified B2/B1 IDs')
    gated(admission,run_id,'P')
    b1 = run_id.startswith('PD-V6-B1-')
    # B1 预留 Worker 停止、Store 释放以及双机归零观察的完整窗口。
    cleanup_reserve = (660 if direct_s1 and b1 else 420) if b1 else 120
    if min(n['booking_end_wall'] for n in admission['nodes'].values())-admission['deadline_wall'] < cleanup_reserve:
        raise ValueError(f'cleanup requires a {cleanup_reserve}s reservation tail')
    with (LOCAL['P']/'locks/phase1a.lock').open('a') as lock:
        fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        deadline=time.monotonic_ns()+int((admission['deadline_wall']-time.time())*SECOND)
        p=plan(run_id,sequence,'P',closure,**options)
        argv=['python3','-B',BASE/'v6_local_worker.py','plan',run_id,sequence,
              *(['--closure-model',closure] if closure else [])]
        if formal and not direct_s1:
            argv+=['--config-lock',options['config_lock'],'--config-lock-sha256',options['config_lock_sha256']]
        if b1_formal and not direct_s1:
            argv+=['--b2-receipts',options['b2_receipts']]
        d=json.loads(subprocess.check_output(cmd('D',argv),timeout=20))
        if (BASE/'nvme-config-lock.json').is_file():
            from v7_disk_ledger import verify_nvme_launch
            verify_nvme_launch(BASE, admission, {'P': p, 'D': d})
        if formal and any((worker['engine']['tensor_parallel_size'],worker['engine'].get('data_parallel_size',1)) != (8,1)
                          for worker in d['workers'].values()):
            raise ValueError('formal B2 needs qualified TP8/DP1 until the NIXL recorder verifies each Decode DP lane')
        fixtures={}
        if production:
            for code,pin in LONG_FIXTURE_SHA256.items():
                raw=(BASE/'v7-stage-a'/f'{code}-long-32768.json').read_bytes()
                if sha256(raw).hexdigest()!=pin:
                    raise ValueError(f'{code} long fixture differs from the frozen tokenization and gold')
                fixture,=json.loads(raw)
                cap=min(item['workers'][code]['engine']['max_model_len'] for item in (p,d))
                model,=p['workers'][code]['engine']['served_model_name']
                long_request(fixture,model,cap)
                fixtures[code]=(fixture,raw,cap)
        ready=insist(both(lambda r:preflight(p) if r=='P' else json.loads(
            subprocess.check_output(cmd(r,[*argv[:3],'preflight',*argv[4:]]),timeout=24))))
        round_=Round(LOCAL['P']/'runs'/run_id,dict(P=p,D=d),deadline,closure,sequence)
        key=secrets.token_hex(32)
        insist(both(lambda role:prepare(role,round_,admission,key)))
        save(round_.root/'preflight.json',ready)
        for role,item in dict(P=p,D=d).items():
            save(round_.root/f'plan-{role}.json',item)
        if production:
            round_.production_reference=reference
            round_.production_thresholds=thresholds
            round_.production_fixtures=fixtures
            round_.production_gsm8k=gsm8k_fixture
            round_.production_gsm8k_limits=gsm8k_limits
            archive=round_.root/'gsm8k'
            archive.mkdir()
            with (archive/'reference.json').open('xb') as target:
                target.write(reference_raw)
        argv=lambda verb:['python3','-B',BASE/'v6_sidecars.py',verb,run_id,sequence,
                          *(['--closure-model',closure] if closure else [])]
        booking_end=min(n['booking_end_wall'] for n in admission['nodes'].values())
        sampler=start_memory(run_id,booking_end)
        def check_probe_memory():
            check_b1_memory(run_id)
            check_memory(sampler)

        round_.check_memory = check_probe_memory
        measured_begin=sampler.begin_ns
        segments=[]
        clean=[]
        memory=None
        released=None
        errors=[]
        scores=None
        started_sides={}
        disk=None
        try:
            setup_begin=time.monotonic_ns()
            sides=both(lambda r:round_.action(r,argv('start'),round_.root/f'sidecar-start-{r}',remaining(deadline)))
            started_sides=sides
            setup_end=time.monotonic_ns()
            save(round_.root/'services-start.json',sides)
            save(round_.root/'services-setup-clock.json',dict(clock='CLOCK_MONOTONIC',role='P',
                 begin_ns=setup_begin,end_ns=setup_end))
            insist(sides)
            round_.check_memory()
            round_.lmcache_cid=sides['P']['services']['lmcache']['container_id']
            if formal:
                cid=round_.lmcache_cid
                expected={'P':{'lmcache','store'},'D':{'store'}} if b1_formal else {'P':{'lmcache'},'D':set()}
                if (any(set(sides[role]['services'])!=expected[role] for role in ROLES)
                        or sides['P']['services']['lmcache']['pool_gib']!=813
                        or not re.fullmatch(r'[0-9a-f]{64}',cid)
                        or read(round_.root/'memory-containers'/f'{cid}.json')!=dict(
                            run_id=run_id,service='lmcache',container_id=cid)):
                    raise ValueError('formal v7 must register one P-side 813 GiB Host KV pool and the expected sidecars')
                if b1_formal and any(sides[role]['services']['store']['pool_gib']!=864 for role in ROLES):
                    raise ValueError('formal B1 requires both 864 GiB Store pools')
            if p['baseline']=='B1':
                round_.interstage_baseline=capture_vram(round_.root,'sidecars-only',deadline)
            with router(round_,key):
                segments.extend(round_.rows(qualify_host_kv))
            if b1_formal:
                disk=archive_disk_ledger(round_.root)
        except (Exception,KeyboardInterrupt) as error:
            errors.append(f'{type(error).__name__}: {error}')
        finally:
            cleanup=round_.root/'cleanup'
            cleanup.mkdir()
            def stop_worker(model):
                place=cleanup/model
                place.mkdir()
                stop_timeout = 200 if direct_s1 and b1 and model == 'K' else 90
                return dict(model=model,roles=round_.stop(model,place,stop_timeout,optional=True))
            with ThreadPoolExecutor(max_workers=3) as pool:
                clean.extend(pool.map(stop_worker,list(round_.worker_steps)))
            sidecar_stop_timeout=210 if b1 else 70
            sides=both(lambda r:round_.action(r,argv('stop'),cleanup/f'sidecar-stop-{r}',sidecar_stop_timeout))
            save(cleanup/'services-stop.json',sides)
            if any(not a.get('ok') for a in sides.values()) or any(not a.get('ok') or a.get('receipt',{}).get('exit_code',0)!=0
                              for c in clean for a in c['roles'].values()):
                errors.append('one or more owned components failed to stop normally')
            measured_end=time.time_ns()
            try:
                services={r:[f'worker-{k}' for k in p['workers']] for r in ROLES}
                services['P'].append('lmcache')
                if p['baseline']=='B1':
                    for r in ROLES:
                        services[r].append('store')
                memory=finish_memory(sampler,measured_begin,measured_end,services)
            except Exception as error:
                errors.append(f'memory audit: {error}')
            try:
                released=release(run_id,booking_end)
            except Exception as error:
                errors.append(f'release audit: {error}')
            def drop_key(role):
                path=round_.roots[role]/'api-key'
                subprocess.run(cmd(role,['python3','-B','-c',
                                         'from pathlib import Path;import sys;Path(sys.argv[1]).unlink(missing_ok=True)',
                                         path]),timeout=12,check=True,capture_output=True)
                return dict(ok=True)
            key_receipts=both(drop_key)
            save(cleanup/'api-key-cleanup.json',key_receipts)
            if any(not row['ok'] for row in key_receipts.values()):
                errors.append('run API key cleanup incomplete')
        result=dict(protocol='v6',run_id=run_id,baseline=p['baseline'],sequence=sequence,closure_model=closure,
                    segments=segments,expected_segments=len(p['steps']),gsm8k=scores,worker_cleanup=clean,
                    memory=memory,release=released,errors=errors)
        result['passed']=bool(not errors and len(segments)==len(p['steps']) and memory and memory.get('passed')
                              and released and released.get('passed'))
        if formal:
            tag='v7-b1' if b1_formal else 'v7-b2'
            result.update(protocol=tag,v7_config_lock_sha256=p['v7_config_lock_sha256'],
                          host_kv_pool_container_id=round_.lmcache_cid)
            if direct_s1:
                result.update(qualification=f'direct-{sequence.lower()}',worker_inputs_sha256=p['worker_inputs_sha256'])
            if b1_formal:
                result.update(v7_b2_handoff=p['v7_b2_handoff'],disk_ledger=disk,store_pool_container_ids={
                    role:started_sides.get(role,{}).get('services',{}).get('store',{}).get('container_id')
                    for role in ROLES})
            if production:
                result.update(protocol=f'{tag}-production-closure',models=round_.production_models,
                              gsm8k_reference=dict(path='gsm8k/reference.json',sha256=GSM8K_REFERENCE_SHA256,
                                                   minimum_correct=thresholds,accuracy_gate=False,
                                                   max_tokens_by_model=gsm8k_limits))
            else:
                result['production_closure_sha256']=closure_sha
            if result['passed']:
                try:
                    accept=verify_formal_b1_result if b1_formal else verify_formal_b2_result
                    result['formal_acceptance']=accept(result)
                    if production:
                        verify_b2_production_quality(round_.root,result)
                except (KeyError,OSError,TypeError,ValueError) as error:
                    result['passed']=False
                    errors.append(f'formal acceptance: {error}')
        save(round_.root/'result.json',result)
        return result


def main():
    parser=ArgumentParser(description=__doc__)
    parser.add_argument('run_id')
    parser.add_argument('sequence',choices=('S1','S2','S3'))
    parser.add_argument('--closure-model',choices=('K','G','D'))
    parser.add_argument('--admission',type=Path,required=True)
    a=parser.parse_args()
    if NODES[socket.gethostname().split('.')[0]]!='P' or not re.fullmatch(RUN,a.run_id):
        parser.error('v6 rounds are dispatched from P with a valid run ID')
    def interrupt(*_):
        raise KeyboardInterrupt('v6 round termination requested')
    signal.signal(signal.SIGTERM,interrupt)
    result=run(a.run_id,a.sequence,a.closure_model,read(a.admission))
    print(json.dumps(dict(run_id=a.run_id,passed=result['passed'],segments=len(result['segments']),
                          expected_segments=result['expected_segments'],
                          receipt=str(LOCAL['P']/'runs'/a.run_id/'result.json'))))
    raise SystemExit(0 if result['passed'] else 1)


if __name__=='__main__':
    main()
