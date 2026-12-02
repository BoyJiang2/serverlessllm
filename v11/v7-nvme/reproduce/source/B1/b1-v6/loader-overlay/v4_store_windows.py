"""Bounded byte windows for one sealed V4 grouped Store rank."""

from b2_store_staging_contract import Span, mem_copy_chunks, tensor_signature


def tensor_geometry(rows):
    return {name: {key: row[key] for key in ('shape', 'stride', 'dtype', 'bytes', 'alias')
                   if key in row} for name, row in rows.items()}


def plan_group(rows, index, payload_bytes, capacity):
    """Partition the checked Store index into staging batches without dtype conversion."""
    canonical = {name: row for name, row in rows.items() if row['bytes'] and 'alias' not in row}
    if (type(capacity) is not int or capacity <= 0 or type(payload_bytes) is not int
            or payload_bytes <= 0 or not canonical or set(canonical) != set(index)):
        raise ValueError('Invalid grouped Store canonical coverage or staging size')
    extents = []
    for name, row in canonical.items():
        source, size, shape, stride, dtype = index[name]
        if ((size, shape, stride, dtype) != (row['bytes'], row['shape'], row['stride'], row['dtype'])
                or type(source) is not int or type(size) is not int
                or not 0 <= source <= payload_bytes - size or size <= 0):
            raise ValueError(f'Invalid grouped Store index extent: {name}')
        extents.append((source, size, name))
    batches, batch, used, end = [], [], 0, 0
    for source, size, name in sorted(extents):
        if source < end:
            raise ValueError(f'Overlapping grouped Store index extent: {name}')
        end = source + size
        position = 0
        while position < size:
            if used == capacity:
                batches.append(tuple(batch))
                batch, used = [], 0
            count = min(size - position, capacity - used)
            batch.append(Span(name, source + position, position, used, count))
            position += count
            used += count
    if batch:
        batches.append(tuple(batch))
    return tuple(batches)


def copy_group(rows, index, payload_bytes, targets, stage, receive, sync):
    """Commit each confirmed window into the existing tensor storage exactly once."""
    import torch

    if tensor_signature(targets, contiguous=True) != tensor_geometry(rows):
        raise ValueError('Grouped Store destination topology or alias differs')
    if (stage.dtype != torch.uint8 or stage.ndim != 1 or not stage.is_contiguous()
            or any(t.device != stage.device or (t.numel() and
                   t.untyped_storage().data_ptr() == stage.untyped_storage().data_ptr())
                   for t in targets.values())):
        raise ValueError('Grouped Store staging device or storage differs')
    batches = plan_group(rows, index, payload_bytes, stage.numel())
    with torch.no_grad():
        for batch_id, batch in enumerate(batches):
            receive(batch_id, mem_copy_chunks(batch), stage)
            for span in batch:
                raw = targets[span.name].detach().reshape(-1).view(torch.uint8)
                raw.narrow(0, span.parameter, span.size).copy_(
                    stage.narrow(0, span.staging, span.size))
            sync()
    return len(batches)
