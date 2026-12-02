"""Export GLM-5.3 before vLLM finalization and restore it through SLLM Store."""

import dataclasses
import fcntl
import gc
import hashlib
import importlib.metadata
import json
import os
import time
from pathlib import Path

import torch
from sllm_store.torch import load_dict_owned, save_dict
from sllm_store.v4_state import write_once
from vllm.distributed import get_tensor_model_parallel_rank
from vllm.model_executor.model_loader import register_model_loader
from vllm.model_executor.model_loader.base_loader import BaseModelLoader
from vllm.model_executor.model_loader.default_loader import DefaultModelLoader


EXPORT = 'sllm_glm53_raw_export'
RESTORE = 'sllm_glm53_raw_restore'
FORMAT = 'sllm-glm53-fp8-raw-v1'
RANKS = 8


def named_weights(model):
    tensors = dict(model.named_parameters(remove_duplicate=False))
    for prefix, module in model.named_modules(remove_duplicate=False):
        for name, buffer in module.named_buffers(recurse=False, remove_duplicate=False):
            if name not in module._non_persistent_buffers_set:
                key = f'{prefix}.{name}' if prefix else name
                tensors[key] = buffer
    return tensors


def describe(tensors):
    rows, storage = {}, {}
    for name, tensor in tensors.items():
        if not tensor.is_contiguous():
            raise ValueError(f'Noncontiguous serialized weight {name}')
        view = (list(tensor.shape), list(tensor.stride()), str(tensor.dtype))
        size = tensor.numel() * tensor.element_size()
        row = dict(shape=view[0], stride=view[1], dtype=view[2], bytes=size)
        if size:
            key = (str(tensor.device), tensor.untyped_storage().data_ptr())
            geometry = (tensor.storage_offset(), view)
            canonical, original = storage.setdefault(key, (name, geometry))
            if original != geometry:
                raise ValueError(f'Overlapping serialized views: {canonical} and {name}')
            if canonical != name:
                row['alias'] = canonical
        rows[name] = row
    return rows


def wait_to_export(rank):
    """Let all ranks finish SafeTensors reads before starting CPU staging."""
    root = Path('/output')
    write_once(root / f'raw-ready-{rank}.json', dict(ns=time.monotonic_ns()))
    deadline = int(os.environ['GLM53_DEADLINE_NS'])
    while not all((root / f'raw-ready-{i}.json').exists() for i in range(RANKS)):
        if time.monotonic_ns() >= deadline:
            raise TimeoutError('Timed out waiting for the raw export cohort')
        time.sleep(1)


class RawLoader(BaseModelLoader):
    def __init__(self, load_config):
        super().__init__(load_config)
        extra = load_config.model_loader_extra_config
        assert set(extra) == {'store', 'identity'}
        self.root = Path(extra['store'])
        self.identity = extra['identity']
        assert self.identity['format'] == FORMAT
        assert importlib.metadata.version('vllm') == self.identity['vllm'] == '0.30.0'
        assert torch.__version__ == self.identity['torch'] == '2.13.0+cu130'

    def download_model(self, model_config):
        assert Path(model_config.model).is_dir()

    def create_model(self, vllm_config, model_config, prefix=''):
        assert vllm_config.parallel_config.tensor_parallel_size == RANKS
        assert vllm_config.parallel_config.pipeline_parallel_size == 1
        assert model_config.hf_config.model_type == 'glm_moe_dsa'
        assert model_config.quantization == 'fp8' and model_config.dtype == torch.bfloat16
        config = Path(model_config.model) / 'config.json'
        assert hashlib.sha256(config.read_bytes()).hexdigest() == self.identity['config_sha256']
        return super().create_model(vllm_config, model_config, prefix)


class ExportLoader(RawLoader):
    def __init__(self, load_config):
        super().__init__(load_config)
        self.native = DefaultModelLoader(dataclasses.replace(
            load_config, load_format='safetensors', model_loader_extra_config={},
        ))

    def load_weights(self, model, model_config):
        self.native.load_weights(model, model_config)
        assert not getattr(model.model, '_pending_indexer_wk_fp8', None)
        rank = get_tensor_model_parallel_rank()
        tensors = named_weights(model)
        rows = describe(tensors)
        wait_to_export(rank)
        directory = self.root / f'rank_{rank}'
        directory.mkdir()
        # Two concurrent ranks cap CPU staging at roughly 180 GiB.
        with (Path('/output') / f'raw-export-slot-{rank % 2}.lock').open('a') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            assert time.monotonic_ns() < int(os.environ['GLM53_DEADLINE_NS'])
            copied = {}
            for name, row in rows.items():
                if row['bytes'] and 'alias' not in row:
                    value = tensors[name].detach().cpu().contiguous()
                    if value.storage_offset() or value.untyped_storage().nbytes() != row['bytes']:
                        value = value.clone()
                    copied[name] = value
            save_dict(copied, str(directory))
            del copied, value
            for path in directory.iterdir():
                with path.open('rb') as stream:
                    os.fsync(stream.fileno())
                    if path.name.startswith('tensor.data_'):
                        os.posix_fadvise(stream.fileno(), 0, 0, os.POSIX_FADV_DONTNEED)
            write_once(directory / 'raw_state.json', dict(
                identity=self.identity, rank=rank, tensors=rows,
                state='before_quantization_postprocessing',
            ))


class RestoreLoader(RawLoader):
    def create_model(self, vllm_config, model_config, prefix=''):
        model = super().create_model(vllm_config, model_config, prefix)
        rank = get_tensor_model_parallel_rank()
        self.directory = self.root / f'rank_{rank}'
        state = json.loads((self.directory / 'raw_state.json').read_bytes())
        weights = named_weights(model)
        self.rows = describe(weights)
        if state != dict(identity=self.identity, rank=rank, tensors=self.rows,
                         state='before_quantization_postprocessing'):
            raise ValueError(f'Store raw layout or identity mismatch for rank {rank}')
        for tensor in weights.values():
            if tensor.numel():
                tensor.data = torch.empty(0, device=tensor.device, dtype=tensor.dtype)
        gc.collect()
        torch.cuda.empty_cache()
        return model

    def load_weights(self, model, model_config):
        root = Path(os.environ['STORAGE_PATH']).resolve()
        relative = self.directory.resolve().relative_to(root)
        loaded = load_dict_owned(str(relative), {'': torch.cuda.current_device()},
                                 storage_path=str(root))
        expected = {name: row for name, row in self.rows.items()
                    if row['bytes'] and 'alias' not in row}
        if describe(loaded) != expected:
            raise ValueError(f'Store returned the wrong tensors for {relative}')
        model._sllm_storage_owners = tuple(loaded.values())
        for name, tensor in named_weights(model).items():
            row = self.rows[name]
            if row['bytes']:
                tensor.data = loaded[row.get('alias', name)]


def register():
    register_model_loader(EXPORT)(ExportLoader)
    register_model_loader(RESTORE)(RestoreLoader)
