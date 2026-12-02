"""V4 padded KV views over the existing LMCache VMM IPC transport."""

from array import array
from contextlib import contextmanager
import os
import resource
import socket
import time
from threading import Event, Lock, Thread

from lmcache.v1.platform.cuda.ipc_wrapper import VmmCudaIPCWrapper


FD_BATCH = 128
MAX_PENDING = 8 * 243
ID_BYTES = 16
IO_TIMEOUT = 2.0


def _span(shape, stride):
    if (len(shape) != len(stride) or len(shape) < 2
            or any(type(n) is not int or n <= 0 for n in shape)
            or any(type(step) is not int or step <= 0 for step in stride)):
        raise ValueError('Expected a nonempty, dimension-0-padded KV view')
    block = 1
    for n, step in zip(reversed(shape[1:]), reversed(stride[1:]), strict=True):
        if step != block:
            raise ValueError('Only padding between KV blocks is supported')
        block *= n
    if stride[0] < block:
        raise ValueError('KV blocks overlap or have a negative stride')
    return (shape[0] - 1) * stride[0] + block


class PaddedVmmCudaIPCWrapper(VmmCudaIPCWrapper):
    """Carry layout metadata in the existing DeviceIPCWrapper wire envelope."""

    def __init__(self, view, allocations):
        self.padded_shape, self.padded_stride = tuple(view.shape), tuple(view.stride())
        span = _span(self.padded_shape, self.padded_stride)
        start = view.data_ptr()
        span_bytes = span * view.element_size()
        storage = view.untyped_storage()
        if span_bytes + view.storage_offset() * view.element_size() > storage.nbytes():
            raise ValueError('Padded KV span exceeds its tensor storage')
        if not any(base <= start and start + span_bytes <= base + size
                   for base, size in allocations.items()):
            raise ValueError('Padded KV span exceeds the live CuMem KV allocation')
        flat = view.as_strided((span,), (1,), storage_offset=view.storage_offset())
        super().__init__(flat)

    def to_tensor(self):
        span = _span(self.padded_shape, self.padded_stride)
        if (self.shape != (span,) or self.stride != (1,) or self.storage_offset != 0
                or self._nbytes != span * self.dtype.itemsize
                or not 0 <= self._alloc_offset <= self._alloc_size - self._nbytes
                or self._alloc_offset % self.dtype.itemsize):
            raise ValueError('Padded KV IPC metadata does not match the exported span')
        flat = super().to_tensor()
        return flat.as_strided(self.padded_shape, self.padded_stride,
                               storage_offset=flat.storage_offset())


def _send_fds(path, payload):
    ids = [key for key, _ in payload]
    if any(len(key) != ID_BYTES for key in ids) or len(set(ids)) != len(ids):
        raise ValueError('Duplicate or invalid VMM export ID')
    with socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET) as wire:
        wire.settimeout(IO_TIMEOUT)
        wire.connect(path)
        for offset in range(0, len(payload), FD_BATCH):
            batch = payload[offset:offset + FD_BATCH]
            keys, fds = zip(*batch, strict=True)
            data = b''.join(keys)
            if socket.send_fds(wire, [data], fds) != len(data):
                raise RuntimeError('Partial VMM FD batch send')
            if wire.recv(1) != b'1':
                raise RuntimeError('LMCache rejected a VMM FD batch')

@contextmanager
def fd_receiver(path, *, ttl=60.0):
    """Yield a resolver for LMCache, closing unclaimed descriptors on timeout."""
    soft_limit, _ = resource.getrlimit(resource.RLIMIT_NOFILE)
    if soft_limit != resource.RLIM_INFINITY and soft_limit < MAX_PENDING + FD_BATCH + 128:
        raise RuntimeError('V4 FD receiver requires a larger RLIMIT_NOFILE')
    pending = {}
    lock = Lock()
    stop = Event()
    ancillary_bytes = socket.CMSG_SPACE(FD_BATCH * array('i').itemsize)

    def expire(now):
        for key in [key for key, (_, deadline) in pending.items() if deadline <= now]:
            fd, _ = pending.pop(key)
            os.close(fd)

    def resolve(key):
        with lock:
            expire(time.monotonic())
            fd, _ = pending.pop(key)
            return fd

    def accept_batches():
        while not stop.is_set():
            with lock:
                expire(time.monotonic())
            try:
                wire, _ = listener.accept()
            except TimeoutError:
                continue
            with wire:
                wire.settimeout(IO_TIMEOUT)
                while not stop.is_set():
                    fds = []
                    try:
                        data, ancillary, flags, _ = wire.recvmsg(
                            ID_BYTES * FD_BATCH, ancillary_bytes, socket.MSG_CMSG_CLOEXEC
                        )
                        for level, kind, raw in ancillary:
                            if level == socket.SOL_SOCKET and kind == socket.SCM_RIGHTS:
                                fds.extend(array('i', raw))
                        if not data and not fds:
                            break
                        keys = [data[i:i + ID_BYTES] for i in range(0, len(data), ID_BYTES)]
                        with lock:
                            now = time.monotonic()
                            expire(now)
                            valid = (not flags & (socket.MSG_TRUNC | socket.MSG_CTRUNC)
                                     and 0 < len(data) == ID_BYTES * len(fds)
                                     and len(set(keys)) == len(keys)
                                     and not pending.keys() & set(keys)
                                     and len(pending) + len(fds) <= MAX_PENDING)
                            if valid:
                                pending.update((key, (fd, now + ttl))
                                               for key, fd in zip(keys, fds, strict=True))
                                fds.clear()
                        wire.sendall(b'1' if valid else b'0')
                        if not valid:
                            break
                    except (ConnectionError, TimeoutError):
                        break
                    finally:
                        for fd in fds:
                            os.close(fd)

    with socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET) as listener:
        listener.bind(path)
        try:
            listener.listen(8)
            listener.settimeout(.2)
            thread = Thread(target=accept_batches, daemon=True)
            thread.start()
            try:
                yield resolve
            finally:
                stop.set()
                thread.join(timeout=IO_TIMEOUT + 1)
                with lock:
                    expire(float('inf'))
                if thread.is_alive():
                    raise RuntimeError('VMM FD receiver did not shut down')
        finally:
            os.unlink(path)


def wrap_v4_kv_caches(kv_caches):
    """Replace worker_transfer.wrap_kv_caches only in the V4 Sleep worker."""
    from lmcache.v1.gpu_connector.kv_format.contiguity import attempt_permute_to_contiguous_view
    from vllm.device_allocator.cumem import CuMemAllocator

    allocations = {
        ptr: entry.handle[1]
        for ptr, entry in CuMemAllocator.get_instance().pointer_to_data.items()
        if entry.tag == 'kv_cache' and not getattr(entry, 'is_asleep', False)
    }
    wrappers = []
    try:
        for name, tensor in kv_caches.items():
            try:
                view = attempt_permute_to_contiguous_view(tensor)
                wrappers.append(PaddedVmmCudaIPCWrapper(view, allocations))
            except Exception as exc:
                raise RuntimeError(f'V4 VMM registration rejected {name}') from exc
        payload = [fd for wrapper in wrappers if (fd := wrapper.fd_payload()) is not None]
        if payload:
            _send_fds(os.environ['V4_SLEEP_FD_SOCKET'], payload)
        return wrappers
    finally:
        for wrapper in wrappers:
            wrapper.close()
