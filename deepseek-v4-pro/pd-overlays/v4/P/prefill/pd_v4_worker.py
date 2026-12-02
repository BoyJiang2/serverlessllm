"""TP8 V4 Sleep L2 Worker extensions for P/NIXL+LMCache and D/NIXL."""
import time

from pd_nixl_worker import PDV4DecodeWorkerExtension, require
from v4_sleep_worker import V4SleepWorkerExtension, pd_v4_lmcache_child


class PDV4PrefillWorkerExtension(V4SleepWorkerExtension, PDV4DecodeWorkerExtension):
    def sllm_sleep_kv_rebind(self, operation):
        methods = {'drain': 'observe', 'unregister': 'unregister',
                   'asleep': 'observe', 'register': 'register'}
        connector = pd_v4_lmcache_child()
        state = self.sllm_v4_sleep_kv(methods[operation])
        if operation == 'drain':
            # 先观测挂起的传输，再在移除注册前确认原上下文排空。
            adapter = connector.worker_adapter
            self._v4_sleep_collect(adapter, deadline=time.monotonic() + 30)
            futures = (*adapter.store_futures.values(), *(f for f, _ in adapter.retrieve_futures.values()))
            require(not self._v4_pending and all(f.query() and f.result(timeout=0) is True for f in futures),
                    'V4 PD Host KV transfers did not drain')
            state = self.sllm_v4_sleep_kv('observe')
        require(not state['pending'], 'V4 PD Host KV transfers remain pending')
        bound = operation in ('drain', 'register')
        require(state['bound'] is bound and state['asleep'] is (operation == 'asleep'),
                'V4 PD Host KV binding and mapping state differ')
        if bound:
            exports = connector._pd_v4_export_ids
            require(len(exports) == self._pd_nixl_view_count and len(set(exports)) == len(exports),
                    'V4 PD Host KV registration omitted export identifiers')
        else:
            exports = []
        if operation == 'drain':
            self._pd_v4_before_sleep_exports = set(exports)
        elif operation == 'register':
            require(hasattr(self, '_pd_v4_before_sleep_exports')
                    and not self._pd_v4_before_sleep_exports.intersection(exports),
                    'V4 PD reused Host KV export IDs after wake')
            del self._pd_v4_before_sleep_exports
        return dict(state, export_ids=exports, pending_stores=0, pending_retrieves=0)
