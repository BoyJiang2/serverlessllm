"""Verify the ordered v6 results and write their report."""
from argparse import ArgumentParser
import csv
import fcntl
import json
import math
from pathlib import Path
import re
from statistics import median

from sample_memory import B1_MIN_AVAILABLE, b1_memory_policy
from v6_local_worker import save
from v6_observe import release_report
from v6_plan import BASE, LOCAL, MATRIX, RUN, digest, read, sequence_steps
from v6_probe import check_response, metrics_delta, probe_request, validate_transfer
from v6_round import decode_reads, request_route, routes_for, stage_timing
from v6_switch import switch_metrics

RUNS = LOCAL['P']/'runs'
GIB = 1 << 30
MODELS = {'K':'Kimi-K2.6','G':'GLM-5.3','D':'DeepSeek-V4-Pro'}
ROLES = ('P','D')
TIMES = ('weights_s','checkpoint_reload_s','gpu_kv_alloc_s','worker_start_to_ready_s',
         'weights_rank_max_s','gpu_kv_alloc_rank_max_s')


def cases(through):
    if through not in ('B1','B2'):
        raise ValueError('expected B2 or B1')
    return [(baseline,sequence,closure) for baseline in (('B2',) if through=='B2' else ('B2','B1'))
            for sequence,closure in [('S1','K'),('S1','G'),('S1','D'),('S1',None),('S2',None),('S3',None)]]


def expect(condition, message):
    if not condition:
        raise ValueError(message)


def file_ref(path):
    return dict(path=str(path),sha256=digest(path))


def contract(run):
    p,d = (read(run/f'plan-{r}.json') for r in ROLES)
    route,_ = routes_for(dict(P=p,D=d))
    frozen = read(MATRIX)
    expect((p['protocol'],p['run_id'],p['role'],d['role'],p['matrix_sha256'])
           ==('v6',run.name,'P','D',digest(MATRIX)), 'run plan is not bound to the current v6 matrix')
    expect(p['baseline']==run.name.split('-')[2] and p['baseline'] in ('B2','B1')
           and p['weight_store_gib']==(0 if p['baseline']=='B2' else 864), 'baseline or weight pool differs')
    steps = sequence_steps(frozen,p['sequence'],p['baseline'],p['closure_model'])
    expect(steps==p['steps'], 'segment order or mode drifted')
    return p,steps,route


def setup_intervals(run, baseline):
    raw=read(run/'services-start.json')
    clock=read(run/'services-setup-clock.json')
    expect((clock['role'],clock['clock'])==('P','CLOCK_MONOTONIC') and
           0<clock['begin_ns']<clock['end_ns'], 'invalid preparation timing on P')
    roles={}
    expected={'P':['lmcache'],'D':[]}
    if baseline=='B1':
        expected={'P':['lmcache','store'],'D':['store']}
    for role in ROLES:
        response=raw[role]
        services=response['services']
        expect(response['ok'] is True and response['role']==role and set(services)==set(expected[role]),
               f'{role} sidecars do not match {baseline}')
        phases=[(services[k]['started_ns'],services[k]['ready_ns']) for k in expected[role]]
        expect(all(0<a<=b for a,b in phases) and all(a[1]<=b[0] for a,b in zip(phases,phases[1:])),
               f'{role} sidecar initialization order changed')
        if role=='P':
            expect(all(clock['begin_ns']<=a<=b<=clock['end_ns'] for a,b in phases),
                   'P sidecar events lie outside controller preparation')
        roles[role]={k:(t[1]-t[0])/1e9 for k,t in zip(expected[role],phases)}
    return dict(wall_s=(clock['end_ns']-clock['begin_ns'])/1e9,roles=roles,
                service_receipt=file_ref(run/'services-start.json'),clock_receipt=file_ref(run/'services-setup-clock.json'))


def audit_run(run):
    try:
        return read_run(run)
    except (OSError, KeyError, TypeError, AttributeError, IndexError, ValueError) as error:
        raise ValueError(f'{run.name}: {error}') from error


def read_run(run):
    path = run/'result.json'
    result = read(path)
    p,steps,route = contract(run)
    same = ('protocol','run_id','baseline','sequence','closure_model')
    expect(all(result[k]==p[k] for k in same) and result['passed'] is True and not result['errors']
           and result['expected_segments']==len(result['segments'])==len(steps), 'run did not pass in full')
    admission_path = run/'gpu-admission.json'
    adm = read(admission_path)
    expect((adm['protocol'],adm['run_id'],adm['matrix_sha256'],adm['user_notified_before_gpu'])
           ==('v6',run.name,p['matrix_sha256'],True) and set(adm['nodes'])==set(ROLES),
           'missing binding to the two-node GPU admission')
    expect(adm['handoff'] in ('prism','explicit_user_handoff') and
           (adm.get('handoff_sha256') if adm['handoff']=='prism' else adm.get('handoff_message')), 'missing takeover evidence')
    gpu_ids=set()
    for role in ROLES:
        node=adm['nodes'][role]
        uuids=node['gpu_uuids']
        expect(len(uuids)==len(set(uuids))==8 and not gpu_ids.intersection(uuids) and node['booking_id']
               and node['initial_memory_mib']==[0]*8 and node['initial_compute_pids']==[], 'expected sixteen admitted idle devices')
        gpu_ids.update(uuids)
    memory_path=run/'memory-both.json'
    memory=read(memory_path)
    expect(memory==result['memory'] and memory['passed'] is True and memory['run_id']==run.name
           and memory['host_kv_registered_pinned_bytes']=={'P':0,'D':0}, 'missing 813 GiB pool or memory qualification')
    begin,end=(memory['prefill'][f'window_{k}_wall_ns'] for k in ('begin','end'))
    peaks={}
    for role,key in zip(ROLES,('prefill','decode')):
        row=memory[key]
        expect(row['passed'] is True and row['role']==role and row['run_id']==run.name
               and (row['window_begin_wall_ns'],row['window_end_wall_ns'])==(begin,end)
               and row['host_peak_bytes']>0, 'invalid host memory evidence')
        if b1_memory_policy(run.name):
            expect(row['min_available_limit_bytes']==B1_MIN_AVAILABLE
                   and row['min_available_bytes']>=B1_MIN_AVAILABLE
                   and row['min_available_sample']['host_bytes']['MemAvailable']==row['min_available_bytes'],
                   'B1 safety floor evidence differs')
        else:
            expect(row['host_peak_bytes']<=1750*GIB, 'invalid historical B2 host memory evidence')
        peaks[role]=row['host_peak_bytes']/GIB
    release_path=run/'release-both.json'
    release=read(release_path)
    expect(release==result['release'] and set(release['nodes'])==set(ROLES)
           and release==release_report(run,release['nodes'],run.name) and release['passed'] is True,
           'missing accepted 16-card release interval')
    last=max(release['nodes'][r]['after']['wall_ns'] for r in ROLES)
    expect(0<begin<end<=last and all(adm['nodes'][r]['booking_start_wall']*1e9<=begin
                                   and last<=adm['nodes'][r]['booking_end_wall']*1e9 for r in ROLES),
           'observations fall outside the admitted booking')
    setup=setup_intervals(run,p['baseline'])
    seen,segments=set(),[]
    for expected,segment in zip(steps,result['segments']):
        step,model,action=(expected[k] for k in ('step','model','action'))
        stepdir=run/f'{step:02d}-{model}'
        expect(all(segment[k]==v for k,v in expected.items()) and segment==read(stepdir/'segment-result.json'),
               f'segment {step} differs from its accepted receipt')
        transition=stepdir/'transition'
        activation=read(transition/'activation.json')
        expect((activation['target'],activation['previous'],activation['mode'])==(model,expected['old_model'],action),
               f'segment {step} activation identity differs')
        probe_dir=stepdir/'probe'
        probe=read(probe_dir/'probe.json')
        request_id=f'{run.name}-{step:02d}-{model}'
        request,spec=probe_request(model,route[model]['served_model_name'])
        response=read(probe_dir/'response.json')
        expect(probe['model']==model and probe['request_id']==request_id
               and read(probe_dir/'request.json')==dict(request_id=request_id,**request)
               and response['id']==probe['response_id']
               and check_response(model,spec,response)==probe['gold']==segment['gold'],
               f'segment {step} request or gold response differs')
        transfer=metrics_delta((probe_dir/'D-metrics-before.prom').read_text(),
                               (probe_dir/'D-metrics-after.prom').read_text())
        validate_transfer(transfer)
        expect(transfer==probe['transfer_metrics_delta'], f'segment {step} D metrics differ from raw scrapes')
        prefill=route[model]['prefill_engine_id']
        native_id,_=request_route(read(stepdir/'request-route.json'),probe,activation,prefill)
        trace=read(stepdir/'trace-D.stdout')
        expect(trace['ok'] is True and read(stepdir/'decode-read-ranks.json')==
               decode_reads(trace['log'],prefill,request_id,native_id), f'segment {step} D READ evidence differs')
        host=read(stepdir/'host-kv.json')
        expect(host['passed'] is True and host['request_id']==request_id and host['engine_request_id']==native_id
               and host['host_hit_tokens']==(512 if model in seen else 0)
               and host['namespace']==route[model]['served_model_name'], f'segment {step} Host KV evidence differs')
        if step and expected['old_model']!=model:
            expect(read(stepdir/'cross-model-namespace.json')['passed'] is True,
                   f'segment {step} lacks old-prefix isolation proof')
        if action=='load_safetensors_cold':
            cold=read(stepdir/'cold-admission.json')
            expect(cold['status']=='pass' and cold['condition']=='cold'
                   and all(cold[r]['run_id']==run.name and cold[r]['segment']==step+1 for r in ROLES),
                   f'segment {step} lacks paired cold page admission')
        timing=switch_metrics(activation,probe)
        role_timing=stage_timing(transition,action)
        expect(segment['timing']==timing and segment['role_stage_timing']==role_timing
               and all(math.isfinite(v) and v>=0 for v in timing.values())
               and all(math.isfinite(v) and v>=0 for role in ROLES for v in role_timing[role].values() if v is not None),
               f'segment {step} timing changed')
        expect(all(role_timing[r]['weights_s'] is not None and role_timing[r]['gpu_kv_alloc_s'] is not None
                   for r in ROLES), f'segment {step} has no complete native weights and KV timing for both nodes')
        seen.add(model)
        segments.append(dict(**expected,host_hit_tokens=host['host_hit_tokens'],rdma_bytes=transfer['rdma_bytes'],
                             decode_prompt_tokens={key:transfer[key] for key in
                                                   ('external_tokens','local_cache_tokens','computed_tokens')},
                             timing=timing,role_stage_timing=role_timing,receipt=file_ref(stepdir/'segment-result.json')))
    score=None
    if p['closure_model']=='G':
        scores=result['gsm8k']
        expect(scores==read(run/'gsm8k/result.json') and scores['total']==len(scores['rows'])==50
               and [row['row'] for row in scores['rows']]==list(range(50))
               and scores['correct']==sum(r['correct'] is True for r in scores['rows']),
               'GLM did not score the frozen 50-question set')
        score=scores['correct']
    return dict(run_id=run.name,case=(p['baseline'],p['sequence'],p['closure_model']),
                receipt=file_ref(path),plans={r:file_ref(run/f'plan-{r}.json') for r in ROLES},
                admission=file_ref(admission_path),memory=file_ref(memory_path),release=file_ref(release_path),
                begin_wall_ns=begin,release_end_wall_ns=last,host_peak_gib=peaks,
                common_zero_seconds=release['common_zero_seconds'],handoff_eligible=release['handoff_eligible'],
                setup=setup,segments=segments,gsm8k_correct=score)


def audit_campaign(run_ids, *, through='B2', runs=RUNS):
    expected=cases(through)
    expect(len(run_ids)==len(expected) and len(set(run_ids))==len(expected) and
           all(re.fullmatch(RUN,run_id) for run_id in run_ids), 'provide distinct v6 run IDs in campaign order')
    rows=[]
    last_release=0
    for run_id,key in zip(run_ids,expected):
        row=audit_run(runs/run_id)
        expect(row['case']==key, f'{run_id} is not the ordered {key} round')
        expect(row['begin_wall_ns']>=last_release, f'{run_id} started before the prior paired release completed')
        rows.append(row)
        last_release=row['release_end_wall_ns']
    return dict(protocol='v6',through=through,passed=True,formal_switches=18*(1 if through=='B2' else 2),
                matrix_sha256=digest(MATRIX),runs=rows)


def report(audit, out):
    expect(audit['through']=='B1' and audit['passed'] is True, 'the final report requires both complete baselines')
    rows=[]
    lines=['# 三模型 1P+1D 切换验收','',
           'P 为 @@P_HOST@@，D 为 @@D_HOST@@。两端 TP8，P 端 Host KV 池为 813 GiB。',
           'B2 使用 SafeTensors 冷读和原 Worker Sleep L2 唤醒。B1 首段 SafeTensors 冷读，后六段从双机 Store 恢复。',
           '','## 三模型闭环','',
           '| 基线 | 模型 | Run ID | P／D RAM 峰值（GiB） | 共同归零（秒） | GSM8K |',
           '|---|---|---|---:|---:|---:|']
    for run in audit['runs']:
        baseline,seq,closure=run['case']
        if closure:
            g='—' if run['gsm8k_correct'] is None else f'{run["gsm8k_correct"]}/50'
            peaks='／'.join(f'{run["host_peak_gib"][r]:.3f}' for r in ROLES)
            lines.append(f'| {baseline} | {MODELS[closure]} | {run["run_id"]} | {peaks} | {run["common_zero_seconds"]:.3f} | {g} |')
            continue
        for x in run['segments']:
            row=dict(baseline=baseline,sequence=seq,run_id=run['run_id'],segment=x['step'],
                     target=MODELS[x['model']],previous=MODELS.get(x['old_model']),action=x['action'],
                     **x['timing'],host_hit_tokens=x['host_hit_tokens'],rdma_bytes=x['rdma_bytes'],**x['decode_prompt_tokens'],
                     host_P_peak_gib=run['host_peak_gib']['P'],host_D_peak_gib=run['host_peak_gib']['D'],
                     end_common_zero_s=run['common_zero_seconds'],evidence=x['receipt']['path'])
            row.update({f'{r}_{k}':x['role_stage_timing'][r].get(k) for r in ROLES for k in TIMES})
            rows.append(row)
    lines.extend(['','## 常驻池准备','',
                  'B1 的 P 端先初始化 LMCache，再初始化 Store。D 端 Store 与 P 端准备并行。'
                  '墙钟取 P 发出准备到双端就绪的实测跨度。','',
                  '| 基线 | 序列 | P LMCache（秒） | P Store（秒） | D Store（秒） | 准备墙钟（秒） |',
                  '|---|---|---:|---:|---:|---:|'])
    for run in audit['runs']:
        baseline,seq,closure=run['case']
        if closure:
            continue
        init=run['setup']
        p,d=(init['roles'][r] for r in ROLES)
        values=[p.get('lmcache'),p.get('store'),d.get('store'),init['wall_s']]
        fields=' | '.join('—' if v is None else f'{v:.3f}' for v in values)
        lines.append(f'| {baseline} | {seq} | {fields} |')
    lines.extend(['','## 首段独立冷启','',
                  '| 基线 | 序列 | 首模型 | T_total（秒） | T_net（秒） |','|---|---|---|---:|---:|'])
    lines.extend(f'| {r["baseline"]} | {r["sequence"]} | {r["target"]} | {r["total_s"]:.3f} | {r["net_s"]:.3f} |'
                 for r in rows if r['segment']==0)
    lines.extend(['','## 正式切换','',
                  'S1 从 Kimi 开始，S2 从 GLM 开始，S3 从 V4 开始。每个基线各 18 个正式切换段。',
                  'T_total 从切换发出到正确完整响应。T_net 只扣除实际阻塞后续启动的释放观察等待。',
                  '首次启动和 Store 恢复分别记录八 rank 的权重和 GPU KV 张量分配包络及 rank 最大值。这些是主机端接点。P 与 D 的阶段各自计时。仅对适用的路径记录 checkpoint 重载。','',
                  '| 基线 | 序列 | 段 | 源模型 → 目标模型 | T_total（秒） | T_net（秒） | Host KV（token） |',
                  '|---|---|---:|---|---:|---:|---:|'])
    lines.extend(f'| {r["baseline"]} | {r["sequence"]} | {r["segment"]} | {r["previous"]} → {r["target"]} | '
                 f'{r["total_s"]:.3f} | {r["net_s"]:.3f} | {r["host_hit_tokens"]} |' for r in rows if r['segment'])
    for baseline in ('B2','B1'):
        selected=[r for r in rows if r['baseline']==baseline and r['segment']]
        lines.extend(['',f'{baseline} 正式切换中位数。T_total 为 {median(r["total_s"] for r in selected):.3f} 秒，'
                         f'T_net 为 {median(r["net_s"] for r in selected):.3f} 秒，有效 n={len(selected)}。'])
    lines.extend(['','逐段数据见 [segments.csv](segments.csv)，原始回执索引见 [evidence-index.json](evidence-index.json)。',''])
    expect(len(rows)==42 and sum(r['segment']>0 for r in rows)==36, 'formal denominator changed')
    out.mkdir(exist_ok=False)
    with (out/'segments.csv').open('x',newline='') as stream:
        writer=csv.DictWriter(stream,fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)
    (out/'FINAL-1P1D-S1S2S3-SUMMARY.md').write_text('\n'.join(lines),encoding='utf-8')
    (out/'evidence-index.json').write_text(json.dumps(audit,indent=2,ensure_ascii=False)+'\n',encoding='utf-8')


def handoff_evidence(audit):
    expect(audit['through']=='B1' and audit['passed'] is True and audit['formal_switches']==36,
           'Prism handoff requires both complete baselines')
    final=audit['runs'][-1]
    expect(final['case']==('B1','S3',None) and final['handoff_eligible'],
           'final round must prove 16-card zero and Shmem < 1 GiB on both nodes')
    result_path=Path(final['receipt']['path'])
    run=result_path.parent
    release=read(run/'release-both.json')
    expect(file_ref(run/'release-both.json')==final['release'] and file_ref(result_path)==final['receipt'],
           'final release or result changed after audit')
    shmem={r:release['nodes'][r]['shmem_bytes'] for r in ROLES}
    expect(all(type(v) is int and 0<=v<GIB for v in shmem.values()), 'invalid final Shmem sample')
    stop=read(run/'cleanup/services-stop.json')
    expected={'P':{'lmcache','store'},'D':{'store'}}
    expect(set(stop)==set(ROLES) and all(
        stop[r]['ok'] is True and stop[r]['role']==r and stop[r]['action']=='stop'
        and stop[r]==read(run/f'cleanup/sidecar-stop-{r}.stdout')
        and set(stop[r]['services'])==expected[r]
        and all(item['gone'] is True for item in stop[r]['services'].values()) for r in ROLES
    ), 'final LMCache and Store shutdown evidence is incomplete')

    def stopped(rows):
        return set(rows)==set(ROLES) and all(row['ok'] is True and row['receipt']['role']==r
            and row['receipt']['stage']=='stopped' and row['receipt']['gone'] is True
            and row['receipt']['exit_code']==0 for r,row in rows.items())

    workers=read(result_path)['worker_cleanup']
    # B1 在每次切换时就删除旧 Worker，末尾只清理最后一个模型。
    expect(len(workers)==1 and workers[0]['model']==final['segments'][-1]['model']
           and stopped(workers[0]['roles']), 'final worker shutdown evidence is incomplete')
    old_stops=[run/f"{row['step']:02d}-{row['model']}"/'transition/old-stop.json'
               for row in final['segments'][1:]]
    expect(all(stopped(read(path)) for path in old_stops), 'B1 switch worker shutdown evidence is incomplete')
    keys=run/'cleanup/api-key-cleanup.json'
    expect(read(keys)=={r:dict(ok=True) for r in ROLES}, 'final API key cleanup evidence is incomplete')
    router=run/'router-exit.json'
    expect(read(router)['exited'] is True, 'final router shutdown evidence is incomplete')
    return dict(protocol='v6',from_project='pd-1p1d-baselines',to_project='prism-pd-1p1d',
                released=True,formal_switches=audit['formal_switches'],matrix_sha256=audit['matrix_sha256'],
                run_ids=[row['run_id'] for row in audit['runs']],last_run_id=final['run_id'],
                release_end_wall_ns=final['release_end_wall_ns'],common_zero_seconds=final['common_zero_seconds'],
                clock_offset_seconds=release['relative_clock_offset_seconds'],
                shmem_bytes=shmem,release=final['release'],worker_shutdown=final['receipt'],
                switch_worker_shutdown=[file_ref(path) for path in old_stops],
                sidecar_shutdown=file_ref(run/'cleanup/services-stop.json'),router_exit=file_ref(router),key_cleanup=file_ref(keys))


def main():
    cli=ArgumentParser(description=__doc__)
    cli.add_argument('run_ids',nargs='+')
    cli.add_argument('--through',choices=('B2','B1'),required=True)
    cli.add_argument('--out',type=Path)
    cli.add_argument('--handoff',action='store_true',help='publish the final Prism handoff with the B1 report')
    args=cli.parse_args()
    if args.handoff and (args.through!='B1' or args.out is None):
        cli.error('--handoff requires --through B1 and --out')
    handoff=None
    if args.handoff:
        # 与运行器共用锁，发布期间不允许本项目启动下一轮。
        handoff=BASE/'receipts/handoff-to-prism.json'
        with (LOCAL['P']/'locks/phase1a.lock').open('a') as lock:
            fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
            expect(not handoff.exists(), 'Prism handoff receipt already exists')
            audit=audit_campaign(args.run_ids,through='B1')
            receipt=handoff_evidence(audit)
            report(audit,args.out)
            save(handoff,receipt|dict(report_index=file_ref(args.out/'evidence-index.json')))
    else:
        audit=audit_campaign(args.run_ids,through=args.through)
        if args.out:
            report(audit,args.out)
    print(json.dumps(dict(through=args.through,passed=True,formal_switches=audit['formal_switches'],
                          run_ids=args.run_ids,handoff=str(handoff) if handoff else None)))


if __name__=='__main__':
    main()
