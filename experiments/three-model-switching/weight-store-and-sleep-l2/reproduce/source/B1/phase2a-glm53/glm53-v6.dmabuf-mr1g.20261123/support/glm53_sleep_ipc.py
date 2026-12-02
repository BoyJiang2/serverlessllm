"""Local POSIX-fd delivery for CuMem-backed GLM-5.3 KV in one container."""

import os
import json
import socket
from pathlib import Path
from threading import Thread


def send_fds(path, payload):
    export_ids, fds = zip(*payload, strict=True)
    with socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET) as wire:
        wire.settimeout(10)
        wire.connect(path)
        socket.send_fds(wire, [b''.join(export_ids)], list(fds))
        assert wire.recv(1) == b'1'


def accept_fds(listener, pending):
    while True:
        wire, _ = listener.accept()
        with wire:
            wire.settimeout(10)
            data, fds, flags, _ = socket.recv_fds(wire, 16 * 128, 128)
            try:
                assert not flags & (socket.MSG_TRUNC | socket.MSG_CTRUNC)
                assert 0 < len(data) == 16 * len(fds)
                batch = dict(zip((data[i:i+16] for i in range(0, len(data), 16)), fds, strict=True))
                assert len(batch) == len(fds) and not pending.keys() & batch.keys()
                assert len(pending) + len(batch) <= 8 * 128
                pending.update(batch)
                fds.clear()
                wire.sendall(b'1')
            finally:
                for fd in fds:
                    os.close(fd)


def start_fd_receiver(path, pending):
    listener = socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET)
    listener.bind(path)
    listener.listen(8)
    Thread(target=accept_fds, args=(listener, pending), daemon=True).start()
    return listener


def wrap_with_fd_delivery(kv_caches):
    from lmcache.v1.gpu_connector.kv_format.contiguity import attempt_permute_to_contiguous_view
    from lmcache.v1.platform.kv_wrap import wrap_one_kv_cache
    from vllm.device_allocator.cumem import CuMemAllocator

    wrappers = []
    try:
        allocations = {ptr: entry.handle[1] for ptr, entry in CuMemAllocator.get_instance().pointer_to_data.items()
                       if entry.tag == 'kv_cache' and not entry.is_asleep}
        rows = []
        for name, tensor in kv_caches.items():
            view = attempt_permute_to_contiguous_view(tensor)
            ptr = view.data_ptr()
            size = view.nbytes
            owner = next(((base, length) for base, length in allocations.items()
                          if base <= ptr and ptr + size <= base + length), None)
            rows.append(dict(name=name, pointer=ptr, bytes=size, shape=list(tensor.shape),
                             stride=list(tensor.stride()), dtype=str(tensor.dtype),
                             normalized_shape=list(view.shape), normalized_stride=list(view.stride()),
                             contiguous=view.is_contiguous(), storage_range=owner))
        with Path(f'/output/vmm-registration-{os.getpid()}.jsonl').open('a') as stream:
            stream.write(json.dumps(rows) + '\n')
        invalid = [row for row in rows if not row['contiguous'] or row['storage_range'] is None]
        assert not invalid, invalid
        for name, tensor in kv_caches.items():
            try:
                wrappers.append(wrap_one_kv_cache(tensor))
            except Exception as error:
                raise RuntimeError(f'VMM export rejected layer {name!r}') from error
        payload = [item for wrapper in wrappers if (item := wrapper.fd_payload()) is not None]
        if payload:
            send_fds(os.environ['GLM53_SLEEP_FD_SOCKET'], payload)
        return wrappers
    finally:
        for wrapper in wrappers:
            wrapper.close()
