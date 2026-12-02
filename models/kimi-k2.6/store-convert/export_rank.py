"""Save the native postprocessed Kimi model with the frozen alias-selection rules."""

import fcntl
from pathlib import Path
import time


class KimiStoreExport:
    def export_kimi_store_rank(self, root, deadline_ns):
        from sllm_store.torch import save_dict
        from sllm_store.vllm_kimi20_loader import ServerlessLLMLoader
        from vllm.distributed import get_tensor_model_parallel_rank

        rank = get_tensor_model_parallel_rank()
        root = Path(root)
        # Limit host staging to two complete ranks at a time.
        with (root.parent / (root.name + f".slot-{rank % 2}.lock")).open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            if time.monotonic_ns() >= deadline_ns:
                raise TimeoutError("Kimi export window expired")
            tensors = ServerlessLLMLoader._filter_subtensors(self.get_model().state_dict())
            copied = {name: value.detach().cpu().contiguous() for name, value in tensors.items()}
            directory = root / f"rank_{rank}"
            directory.mkdir()
            save_dict(copied, str(directory))
        return rank
