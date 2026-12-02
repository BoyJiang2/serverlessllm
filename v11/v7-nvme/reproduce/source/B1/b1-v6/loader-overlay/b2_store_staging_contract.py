"""CPU-verifiable byte transfer contract for one GLM-5.3 raw restore unit.

Store transport and native layerwise postprocessing remain caller-owned. This
module never attaches to a model process and performs no GPU RPC by itself.
"""

import hashlib
import json
import math
import uuid
from typing import NamedTuple


FORMAT = 'sllm-glm53-fp8-raw-v1'
STATE = 'before_quantization_postprocessing'
ELEMENT = {'torch.bfloat16': 2, 'torch.float32': 4, 'torch.float8_e4m3fn': 1}


class Span(NamedTuple):
    name: str
    source: int
    parameter: int
    staging: int
    size: int


def check(ok, detail):
    if not ok:
        raise ValueError(detail)


def plan(state, index, rank, identity, payload_bytes, capacity):
    """Validate the full manifest and cover each canonical byte exactly once."""
    check(state['identity'] == identity and identity['format'] == FORMAT and
          state['rank'] == rank and state['state'] == STATE, 'raw rank identity mismatch')
    check(type(capacity) is int and capacity >= max(ELEMENT.values()) and
          type(payload_bytes) is int and payload_bytes > 0, 'invalid byte capacity')
    rows = state['tensors']
    ranges = []
    for name, row in rows.items():
        shape, stride, dtype, size = (row[k] for k in ('shape', 'stride', 'dtype', 'bytes'))
        check(dtype in ELEMENT and len(shape) == len(stride) and
              all(type(x) is int and x >= 0 for x in (*shape, *stride)) and
              size == math.prod(shape) * ELEMENT[dtype], f'invalid tensor metadata: {name}')
        expected_stride = 1
        if size:
            for extent, step in zip(reversed(shape), reversed(stride)):
                check(extent == 1 or step == expected_stride, f'noncontiguous tensor: {name}')
                expected_stride *= extent
        if 'alias' in row:
            canonical = rows.get(row['alias'], {})
            check('alias' not in canonical and size > 0 and canonical == {
                k: v for k, v in row.items() if k != 'alias'}, f'bad alias: {name}')
        elif size:
            offset, count, ishape, istride, idtype = index[name]
            check((count, ishape, istride, idtype) == (size, shape, stride, dtype) and
                  type(offset) is int and 0 <= offset <= payload_bytes - size,
                  f'invalid Store tensor index: {name}')
            ranges.append((offset, size, name))
    check(set(index) == {name for _, _, name in ranges}, 'unexpected Store tensor index entries')
    ranges.sort()
    batches, batch, used, end = [], [], 0, 0
    for offset, size, name in ranges:
        check(offset >= end, f'overlapping Store tensor range: {name}')
        end = offset + size
        position = 0
        while position < size:
            if used == capacity:
                batches.append(tuple(batch))
                batch, used = [], 0
            count = min(size - position, capacity - used)
            batch.append(Span(name, offset + position, position, used, count))
            used += count
            position += count
    if batch:
        batches.append(tuple(batch))
    return tuple(batches)


def mem_copy_chunks(batch):
    """SllmStoreClient tuples for exactly one ordinary CUDA IPC staging handle."""
    return [(span.source, span.size, span.staging, 0) for span in batch]


def confirmed_reader(client, model_path, device_uuid, ipc_handle, staging_owner, emit):
    """Bind one staging owner and its ordinary CUDA IPC handle to Store RPCs."""
    def read(batch, chunks, staging):
        check(staging is staging_owner, 'staging owner does not match exported IPC handle')
        replica = str(uuid.uuid4())
        emit(dict(status='dispatch', batch=batch, model_path=model_path, replica=replica))
        accepted = client.load_into_gpu(model_path, replica, {device_uuid: chunks},
                                       {device_uuid: [ipc_handle]})
        check(accepted and accepted.model_path == model_path, 'Store dispatch was not confirmed')
        check(client.confirm_model_loaded(model_path, replica) is not False,
              'Store did not confirm completed IPC copy')
        emit(dict(status='confirmed', batch=batch, model_path=model_path, replica=replica))

    return read


def tensor_signature(tensors, *, contiguous=False):
    """Describe shape, dtype and aliases without reading tensor values."""
    result, storage = {}, {}
    for name, tensor in tensors.items():
        check(not contiguous or tensor.is_contiguous(), f'noncontiguous destination: {name}')
        geometry = dict(shape=list(tensor.shape), stride=list(tensor.stride()),
                        dtype=str(tensor.dtype), bytes=tensor.numel() * tensor.element_size())
        row = geometry.copy()
        if row['bytes']:
            key = (str(tensor.device), tensor.untyped_storage().data_ptr())
            canonical, original_offset, original_geometry = storage.setdefault(
                key, (name, tensor.storage_offset(), geometry))
            check((tensor.storage_offset(), geometry) == (original_offset, original_geometry),
                  f'unsupported overlapping storage: {name}')
            if canonical != name:
                row['alias'] = canonical
        result[name] = row
    return result


def restore_unit(rows, batches, raw_targets, staging, fetch_confirm, synchronize,
                 postprocess, kernel_targets, emit):
    """Copy into raw scratch, postprocess once, then commit to kernel originals.

    A caller must supply a complete dependency unit and retain staging plus the
    worker on any unknown RPC completion. A partly copied unit is never usable.
    """
    import torch

    raw = {name: raw_targets[name] for name in rows}
    check(set(raw_targets) == set(rows) and tensor_signature(raw, contiguous=True) == rows,
          'raw destination geometry or alias mismatch')
    check(staging.ndim == 1 and staging.dtype == torch.uint8 and staging.is_contiguous(),
          'staging must be a contiguous uint8 buffer')
    for tensor in (*raw.values(), *kernel_targets.values()):
        check(tensor.device == staging.device, 'destination device mismatch')
        check(not tensor.numel() or
              tensor.untyped_storage().data_ptr() != staging.untyped_storage().data_ptr(),
              'staging aliases a destination')
    raw_storage = {v.untyped_storage().data_ptr() for v in raw.values() if v.numel()}
    check(not raw_storage.intersection(v.untyped_storage().data_ptr()
                                       for v in kernel_targets.values() if v.numel()),
          'raw scratch aliases an original kernel tensor')
    expected = {k: v['bytes'] for k, v in rows.items() if v['bytes'] and 'alias' not in v}
    covered = dict.fromkeys(expected, 0)
    for batch in batches:
        used = 0
        check(batch, 'empty staging batch')
        for span in batch:
            check(span.name in covered and span.parameter == covered[span.name] and
                  span.staging == used and 0 < span.size <= expected[span.name] - span.parameter,
                  f'invalid staged coverage: {span.name}')
            covered[span.name] += span.size
            used += span.size
        check(used <= staging.numel(), 'staging capacity is smaller than the plan')
    check(covered == expected, 'incomplete staged coverage')
    layout = tensor_signature(kernel_targets)
    kernel_refs = {k: (id(v), v.data_ptr()) for k, v in kernel_targets.items()}
    committed, phase, current = 0, 'receive', None
    try:
        with torch.no_grad():
            for current, batch in enumerate(batches):
                phase = 'receive'
                fetch_confirm(current, mem_copy_chunks(batch), staging)
                phase = 'copy_raw'
                for span in batch:
                    target = raw[span.name].reshape(-1).view(torch.uint8)
                    target.narrow(0, span.parameter, span.size).copy_(
                        staging.narrow(0, span.staging, span.size))
                synchronize()
                committed += sum(span.size for span in batch)
                emit(dict(status='batch_copied', batch=current, committed_bytes=committed))
            phase = 'postprocess'
            processed = postprocess(raw)
            check(set(processed) == set(kernel_targets) and
                  tensor_signature({k: processed[k] for k in kernel_targets}) == layout,
                  'postprocessed kernel geometry or alias mismatch')
            phase = 'commit_kernel'
            for name, tensor in kernel_targets.items():
                if 'alias' not in layout[name] and tensor.numel():
                    tensor.copy_(processed[name])
            synchronize()
            check({k: (id(v), v.data_ptr()) for k, v in kernel_targets.items()} == kernel_refs,
                  'original kernel storage changed')
    except Exception as error:
        emit(dict(status='failed', batch=current, phase=phase, committed_bytes=committed,
                  staging_completion_unknown=phase == 'receive', discard_worker=True,
                  error=str(error)))
        raise
    emit(dict(status='complete', batches=len(batches), committed_bytes=committed))


def read_rank(root, rank, completion):
    """Read authenticated metadata and stat data files without faulting payload."""
    directory = root / f'rank_{rank}'
    inventory = next(row for row in completion['ranks'] if row['rank'] == rank)['files']
    check({p.name for p in directory.iterdir()} == set(inventory), 'rank file set mismatch')
    data = 0
    metadata = {}
    for name, expected in inventory.items():
        path = directory / name
        stat = path.stat()
        check(path.is_file() and not path.is_symlink() and
              (stat.st_size, stat.st_mtime_ns) == (expected['bytes'], expected['mtime_ns']),
              f'rank file stat mismatch: {name}')
        if name.startswith('tensor.data_'):
            data += stat.st_size
        else:
            raw = path.read_bytes()
            check(hashlib.sha256(raw).hexdigest() == expected['sha256'], f'rank SHA mismatch: {name}')
            metadata[name] = json.loads(raw)
    return metadata['raw_state.json'], metadata['tensor_index.json'], data
