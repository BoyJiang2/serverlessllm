"""Prefill uses both LMCache rebind and cross-machine NIXL rebind."""
from kimi_sleep_connector import KimiSleepWorkerExtension
from pd_nixl_worker import PDKimiNixlRebindWorkerExtension


class PDKimiPrefillWorkerExtension(KimiSleepWorkerExtension, PDKimiNixlRebindWorkerExtension):
    pass
