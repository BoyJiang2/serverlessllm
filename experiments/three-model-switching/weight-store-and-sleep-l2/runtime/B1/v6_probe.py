"""Capture one model-specific gold request through the v6 Router."""
import json
import math
from pathlib import Path
import time
from urllib.error import HTTPError

from pd_router import DIRECT, forward
from phase1a_probe import metric
from v6_plan import BASE

FIXTURES = {'K':'kimi-reference-probe.json','G':'glm53-candidate-560-probe.json','D':'v4-candidate-560-probe.json'}
METRICS = {
    'rdma_bytes': ('vllm:nixl_bytes_transferred_sum',None),
    'transfers': ('vllm:nixl_bytes_transferred_count',None),
    'descriptors': ('vllm:nixl_num_descriptors_sum',None),
    'errors': ('vllm:nixl_num_failed_transfers_total',None),
    'external_tokens': ('vllm:prompt_tokens_by_source_total','source="external_kv_transfer"'),
    'local_cache_tokens': ('vllm:prompt_tokens_by_source_total','source="local_cache_hit"'),
    'computed_tokens': ('vllm:prompt_tokens_by_source_total','source="local_compute"'),
}


def save(path, data):
    with path.open('x') as stream:
        json.dump(data,stream,indent=2,ensure_ascii=False)
        stream.write('\n')


def probe_request(code, served_model):
    spec = json.loads((BASE/'configs/fixtures'/FIXTURES[code]).read_text())
    if len(spec['input_tokens']) != 560:
        raise ValueError('v6 probe requires the 560-token fixture')
    sampling = spec.get('request',{}).get('sampling',{'temperature':0,'max_tokens':16})
    return dict(model=served_model,prompt=spec['input_tokens'],return_token_ids=True,stream=False,**sampling),spec


def check_response(code, spec, response):
    choice, = response['choices']
    usage = response['usage']
    actual = dict(content=choice['text'],token_ids=choice['token_ids'],finish_reason=choice['finish_reason'],
                  completion_tokens=usage['completion_tokens'],prompt_tokens=usage['prompt_tokens'])
    if usage['prompt_tokens'] != len(spec['input_tokens']) or not isinstance(choice['token_ids'],list) or not choice['token_ids']:
        raise ValueError('response did not return the requested prompt length and raw token IDs')
    if code=='K':
        if actual != spec['expected']:
            raise ValueError('Kimi exact response differs from the frozen gold')
        return 'exact'
    if spec.get('exact_gpu_gold') is not None:
        if actual != spec['exact_gpu_gold']:
            raise ValueError('response differs from the exact GPU gold')
        return 'exact'
    gold = spec['semantic_gold']
    answer = actual['content'].rsplit('</think>',1)[-1] if code=='G' else actual['content']
    if answer.strip() != gold['answer'] or actual['finish_reason'] != gold['finish_reason']:
        raise ValueError('response differs from the frozen semantic gold')
    return 'semantic'


def snapshot(url, deadline_ns):
    timeout = min(4,(deadline_ns-time.monotonic_ns())/1e9)
    if timeout <= 0:
        raise TimeoutError('deadline before metrics scrape')
    with DIRECT.open(url+'/metrics',timeout=timeout) as response:
        return response.read().decode()


def metrics_delta(before, after):
    delta = {key:metric(after,*series)-metric(before,*series) for key,series in METRICS.items()}
    # 兼容旧版本的 source 标签，保留 560 token 的覆盖校验。
    name, label = METRICS['computed_tokens']
    legacy = 'source="computed"'
    current_seen = any(label in row for row in (before, after))
    legacy_seen = any(legacy in row for row in (before, after))
    if legacy_seen:
        if current_seen:
            raise ValueError('ambiguous local compute metric labels')
        delta['computed_tokens'] = metric(after,name,legacy)-metric(before,name,legacy)
    return delta


def validate_transfer(delta, expected=560, *, require_no_compute=False):
    if (any(not math.isfinite(v) or v < 0 for v in delta.values()) or delta['rdma_bytes'] <= 0
            or delta['descriptors'] <= 0 or delta['transfers'] < 8 or delta['errors'] != 0
            or delta['local_cache_tokens'] != 0 or delta['external_tokens'] < 512
            or delta['external_tokens']+delta['computed_tokens']!=expected):
        raise ValueError('D metrics did not prove the expected remote KV use')
    if require_no_compute and (delta['external_tokens'] != expected or delta['computed_tokens'] != 0):
        raise ValueError('D recomputed or failed to receive all requested KV')


def probe(code, router, decode, model_name, request_id, output, deadline_ns, *, long_input=None, require_no_compute=False):
    """Persist raw responses and time receipt. Native transfers still need a rank/group audit."""
    output=Path(output)
    output.mkdir(exist_ok=False)
    if long_input is None:
        body,spec=probe_request(code,model_name)
    else:
        from v7_request_probe import payloads

        fixture, model_len = long_input
        body, = payloads([fixture], model_name, model_len, 'long')
        spec = fixture
    save(output/'request.json',dict(request_id=request_id,**body))
    metrics_begin=time.monotonic_ns()
    before=snapshot(decode,deadline_ns)
    (output/'D-metrics-before.prom').write_text(before)
    begun=time.monotonic_ns()
    timeout=(deadline_ns-begun)/1e9
    if timeout <= 0:
        raise TimeoutError('deadline before dispatch')
    try:
        response=forward(router,'/v1/completions',body,request_id,timeout)
    except HTTPError as e:
        save(output/'http-error.json',dict(status=e.code,body=e.read().decode(errors='replace')))
        raise
    received=time.monotonic_ns()
    save(output/'response.json',response)
    if long_input is None:
        gold=check_response(code,spec,response)
    else:
        from v7_request_probe import certify

        if not certify(spec, body, response):
            raise ValueError('long-context response differs from its frozen gold')
        gold = 'exact' if 'expected_token_ids' in spec else 'semantic'
    prompt_tokens = len(body['prompt'])
    metrics_deadline=min(deadline_ns,received+15_000_000_000)
    while True:
        after=snapshot(decode,metrics_deadline)
        delta=metrics_delta(before,after)
        if (delta['rdma_bytes']>0 and delta['external_tokens']>0 and delta['transfers']>=8
                and delta['external_tokens']+delta['computed_tokens']==prompt_tokens
                or time.monotonic_ns()+10**9>=metrics_deadline):
            break
        time.sleep(0.25)
    metrics_end=time.monotonic_ns()
    (output/'D-metrics-after.prom').write_text(after)
    result=dict(model=code,request_id=request_id,response_id=response['id'],gold=gold,request_monotonic_ns=begun,
                response_monotonic_ns=received,transfer_metrics_delta=delta)
    if require_no_compute:
        result['decode_metrics_window_ns']=[metrics_begin,metrics_end]
    save(output/'probe.json',result)
    validate_transfer(delta, prompt_tokens, require_no_compute=require_no_compute or long_input is not None)
    return result
