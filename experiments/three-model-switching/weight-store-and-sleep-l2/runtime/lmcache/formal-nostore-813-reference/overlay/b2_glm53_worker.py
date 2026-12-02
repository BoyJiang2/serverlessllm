"""Resident GLM-5.3 worker for the joint V11 Sleep L2 command protocol."""

import hashlib
import importlib.metadata
import json
import os
import time
from pathlib import Path

from lmcache_smoke_worker import generate, wait_file, write
from native_worker import check_response


OUTPUT = Path('/output')
PROBE_SHA = '5080d320ad1be516019366446de517865d1df8da8664e94ccfbb9fbf9128b1e6'


def reference_probe(llm):
    messages = [dict(role='user', content='Remember this reference number: 42.\n' +
                     'This is filler text for steady context. ' * 65 + '\nReply with only the reference number.')]
    tokens = llm.get_tokenizer().apply_chat_template(messages, tokenize=True, add_generation_prompt=True,
                                                    reasoning_effort='low')
    if not isinstance(tokens, list):
        tokens = tokens['input_ids']
    digest = hashlib.sha256(json.dumps(tokens, separators=(',', ':')).encode()).hexdigest()
    assert len(tokens) == 548 and digest == PROBE_SHA, (len(tokens), digest)
    write(OUTPUT, 'kv-probe.json', dict(messages=messages, prompt_token_ids=tokens, prefix_tokens=512, sha256=digest))
    return tokens


def run_requests(llm, config, tokens, phase, expected_hit):
    from vllm import SamplingParams

    checks = {}
    for name, ids in (('business', config['prompt_token_ids']), ('kv_fill', tokens)):
        reply = generate(llm, ids, SamplingParams(**config['sampling']))
        write(OUTPUT, f'{phase}-{name}-response.json', reply)
        good = check_response(reply['text'], reply['finish_reason'])
        if name == 'kv_fill':
            good = good and reply['num_cached_tokens'] == expected_hit
        checks[name] = dict(passed=good, gold='42', cached_tokens=reply['num_cached_tokens'])
        write(OUTPUT, f'{phase}-{name}-checks.json', checks[name])
        assert good, checks[name]
    return checks


def command_loop(llm, config, deadline):
    tokens = reference_probe(llm)
    write(OUTPUT, 'ready.json', dict(ns=time.monotonic_ns(), pid=os.getpid()))
    index = 0
    while True:
        path = OUTPUT / f'cmd-{index:04d}.json'
        wait_file(path, deadline)
        command = json.loads(path.read_bytes())
        op, started = command['op'], time.monotonic_ns()
        result = {'op': op, 'started_ns': started}
        if op == 'run':
            result['checks'] = run_requests(llm, config, tokens, command['phase'], command['expected_hit'])
        elif op == 'kv-action':
            rows = llm.collective_rpc('glm53_sleep_rebind', args=(command['action'],), timeout=120)
            assert {row['rank'] for row in rows} == set(range(8)) and len(rows) == 8
            result['receipt'] = rows
        elif op == 'close-probe-session':
            rank = command['rank']
            replies = llm.collective_rpc('glm53_end_session', args=(rank, command['session_id']), timeout=60)
            assert [reply for reply in replies if reply is not None] == [rank]
            result['reply'] = rank
        elif op == 'sleep':
            sleep_begin = time.monotonic_ns()
            llm.sleep(level=2, mode='wait')
            result.update(level=2, sleeping=True, sleep_begin_ns=sleep_begin, sleep_end_ns=time.monotonic_ns())
        elif op == 'wake':
            weight_map_begin = time.monotonic_ns()
            llm.wake_up(tags=['weights'])
            reload_begin = time.monotonic_ns()
            llm.collective_rpc('reload_weights', kwargs=dict(is_checkpoint_format=True),
                               timeout=max(1, (deadline - reload_begin) / 1e9 - 150))
            reload_end = time.monotonic_ns()
            kv_wake_begin = time.monotonic_ns()
            llm.wake_up(tags=['kv_cache'])
            result.update(level=2, sleeping=False, weight_map_begin_ns=weight_map_begin,
                          weight_map_end_ns=reload_begin, checkpoint_reload_begin_ns=reload_begin,
                          checkpoint_reload_end_ns=reload_end, kv_wake_begin_ns=kv_wake_begin,
                          kv_ready_ns=time.monotonic_ns())
        elif op != 'shutdown':
            raise ValueError(op)
        result['finished_ns'] = time.monotonic_ns()
        write(OUTPUT, f'ack-{index:04d}.json', result)
        if op == 'shutdown':
            return
        index += 1


def main():
    from vllm import LLM
    from vllm.config import KVTransferConfig

    assert importlib.metadata.version('vllm') == '0.30.0'
    assert importlib.metadata.version('lmcache') == '0.5.5'
    deadline = int(os.environ['GLM53_DEADLINE_NS'])
    config = json.loads(Path('/frozen-native.json').read_bytes())
    store = os.environ.get('GLM53_B2_STORE')
    if store:
        identity = json.loads(Path('/frozen-identity.json').read_bytes())
        config['engine'].update(load_format='sllm_glm53_b2_inplace',
                                model_loader_extra_config=dict(store=store, identity=identity))
    transfer = KVTransferConfig(kv_connector='SleepLMCacheConnector', kv_role='kv_both',
                                kv_connector_module_path='glm53_sleep_connector', kv_connector_extra_config={
                                    'lmcache.mp.server_urls': [f"tcp://127.0.0.1:{os.environ['V11_B2_LMCACHE_PORT']}"],
                                    'lmcache.mp.use_vmm_api': True,
                                    'lmcache.mp.mp_transfer_mode': 'lmcache_driven',
                                })
    write(OUTPUT, 'waiting.json', dict(ns=time.monotonic_ns(), pid=os.getpid()))
    wait_file(OUTPUT / 'start-model', deadline)
    llm = LLM(**(config['engine'] | dict(enable_sleep_mode=True, kv_transfer_config=transfer,
              disable_hybrid_kv_cache_manager=False,
              worker_extension_cls='b2_glm53_worker.JointGLMSleepWorkerExtension')))
    try:
        command_loop(llm, config, deadline)
    finally:
        llm.llm_engine.engine_core.shutdown()
        write(OUTPUT, 'normal-backend-shutdown.json', dict(ns=time.monotonic_ns()))


class JointGLMSleepWorkerExtension:
    def glm53_sleep_rebind(self, action):
        from glm53_sleep_connector import SleepWorkerExtension
        from vllm.distributed.kv_transfer import get_kv_transfer_group

        adapter = get_kv_transfer_group().worker_adapter
        if action == 'unregister':
            with adapter._heartbeat_lock:
                heartbeat = adapter._heartbeat
                if heartbeat is not None:
                    heartbeat.stop()
                    assert heartbeat._thread is None or not heartbeat._thread.is_alive()
                    adapter._heartbeat = None
        receipt = SleepWorkerExtension.glm53_sleep_rebind(self, action)
        if action == 'register':
            adapter._ensure_heartbeat_started()
        return receipt

    def glm53_end_session(self, rank, session_id):
        from glm53_sleep_connector import SleepWorkerExtension

        return SleepWorkerExtension.glm53_end_session(self, rank, session_id)


if __name__ == '__main__':
    main()
