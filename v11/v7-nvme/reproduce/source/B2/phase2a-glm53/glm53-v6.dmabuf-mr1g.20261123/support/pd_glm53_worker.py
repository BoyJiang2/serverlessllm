from pd_glm53_rebind import PDGLM53NixlWorkerExtension

class JointGLMSleepWorkerExtension:
    def glm53_sleep_rebind(self, action):
        from glm53_sleep_connector import SleepWorkerExtension, get_glm53_sleep_connector

        adapter = get_glm53_sleep_connector().worker_adapter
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

class PDGLM53PrefillWorkerExtension(PDGLM53NixlWorkerExtension, JointGLMSleepWorkerExtension):
    """P 同时保留 LMCache 与 NIXL 的原 Worker 重绑接口。"""
