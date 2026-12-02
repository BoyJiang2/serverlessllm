import glob,hashlib,importlib,json
from pathlib import Path

assert not glob.glob('/dev/nvidia*') and not Path('/dev/infiniband').exists()
from vllm.v1.worker.gpu_worker import Worker
from vllm.v1.engine.core import EngineCoreProc
from vllm.v1.engine.core_client import AsyncMPClient
from vllm.entrypoints.openai import api_server
from pd_kimi_p_worker import PDKimiPrefillWorkerExtension
from pd_nixl_worker import PDKimiNixlRebindWorkerExtension
from pd_1c_control_socket import control_socket
from pd_1c_engine_core import transition
import vllm
assert vllm.__version__ == '0.20.1'
assert hasattr(EngineCoreProc, 'pd_1c_transition') and hasattr(AsyncMPClient,'call_utility_async')
assert 'control_socket' in api_server.run_server_worker.__code__.co_names
assert callable(control_socket) and callable(transition)
for ext in (PDKimiNixlRebindWorkerExtension, PDKimiPrefillWorkerExtension):
    names = {name for name in dir(ext) if not name.startswith('__')}
    overlaps = names.intersection(dir(Worker))
    assert not overlaps, overlaps
    assert 'pd_nixl_worker_rebind' in names
    if ext is PDKimiPrefillWorkerExtension:
        assert 'sllm_sleep_kv_rebind' in names
    print(ext.__name__, sorted(names), flush=True)
for row in json.loads(Path('/pd-staged/manifest.json').read_text())['files'].values():
    module = importlib.import_module(row['import_module'])
    assert Path(module.__file__) == Path(row['image_path']), module.__file__
    assert hashlib.sha256(Path(module.__file__).read_bytes()).hexdigest() == row['sha256']
    print('PIN', module.__name__, row['sha256'], flush=True)
print('PASS exact vLLM image real imports, Worker names and Kimi reload hashes without accelerator device nodes')
