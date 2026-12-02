"""Add host timestamps to native Worker startup while preserving its loaders."""
from contextlib import contextmanager
import os

from vllm.v1.worker.gpu_worker import Worker

from pd_cold_timing import GPU_PROBE_OUTPUT, measure


class TimedWorker(Worker):
    def determine_available_memory(self):
        # 单独记录显存探测，固定 KV 字节和动态预算仍由原生函数处理。
        with measure('gpu_memory_probe', self.rank, self.vllm_config.kv_transfer_config.engine_id,
                     directory=GPU_PROBE_OUTPUT):
            return super().determine_available_memory()

    def load_model(self, *, load_dummy_weights=False):
        if load_dummy_weights:
            return super().load_model(load_dummy_weights=True)
        if os.environ.get('PD_V7_GRAPH_TRACE') == '1':
            from torch.cuda import CUDAGraph
            from v7_graph_trace import install

            if not getattr(CUDAGraph, '_pd_v7_trace_installed', False):
                install(CUDAGraph, f'/output/v7-graph-rank-{self.rank}.jsonl', rank=self.rank)
        with measure('weights', self.rank, self.vllm_config.kv_transfer_config.engine_id):
            return super().load_model(load_dummy_weights=False)

    def initialize_from_config(self, kv_cache_config):
        if getattr(self, 'use_v2_model_runner', False):
            return self._measure_v2_allocation(kv_cache_config)
        runner = self.model_runner
        method = 'initialize_kv_cache_tensors'
        allocate = getattr(runner, method)
        instance_override = method in vars(runner)

        def measured_allocate(*args, **kwargs):
            with measure('gpu_kv_alloc', self.rank, self.vllm_config.kv_transfer_config.engine_id):
                return allocate(*args, **kwargs)

        # 只包正式配置的张量构造，排除 profile、连接器注册和 warmup。
        setattr(runner, method, measured_allocate)
        try:
            return super().initialize_from_config(kv_cache_config)
        finally:
            if instance_override:
                setattr(runner, method, allocate)
            else:
                delattr(runner, method)

    def _measure_v2_allocation(self, kv_cache_config):
        # v0.30 的 V2 Runner 通过 Worker 传入的上下文分配 KV 张量。
        # 定时器只随这个上下文进入和退出，连接器注册和张量绑定在区间外。
        pool = self._maybe_get_memory_pool_context
        method = '_maybe_get_memory_pool_context'
        instance_override = method in vars(self)

        @contextmanager
        def measured_pool(*, tag):
            with measure('gpu_kv_alloc', self.rank, self.vllm_config.kv_transfer_config.engine_id), pool(tag=tag):
                yield

        setattr(self, method, measured_pool)
        try:
            return super().initialize_from_config(kv_cache_config)
        finally:
            if instance_override:
                setattr(self, method, pool)
            else:
                delattr(self, method)
