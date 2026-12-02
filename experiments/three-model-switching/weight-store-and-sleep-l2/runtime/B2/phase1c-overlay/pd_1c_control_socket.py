"""Private Unix-socket binding for the frozen vLLM 1C utility."""
import asyncio
from contextlib import asynccontextmanager
import json
import os
from pathlib import Path
import socket
import stat
import struct


ACTIONS = {'fence', 'sleep', 'restore', 'publish', 'resume'}
LIMIT = 65536


@asynccontextmanager
async def control_socket(engine_client):
    configured = os.environ.get('PD_1C_CONTROL_SOCKET')
    if not configured:
        yield
        return
    path = Path(configured)
    parent = path.parent.stat()
    uid = os.geteuid()
    if (not path.is_absolute() or path.parent.resolve() != path.parent
            or parent.st_uid != uid or stat.S_IMODE(parent.st_mode) != 0o700
            or os.path.lexists(path)):
        raise ValueError('PD control socket requires a new path in a private owned directory')
    control = engine_client.engine_core.call_utility_async
    active = asyncio.Lock()
    closing = False

    async def connection(reader, writer):
        try:
            peer = writer.get_extra_info('socket')
            creds = peer.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize('3i'))
            _, peer_uid, _ = struct.unpack('3i', creds)
            if peer_uid != uid:
                raise PermissionError('unexpected control peer UID')
            request = json.loads(await asyncio.wait_for(reader.readline(), timeout=5))
            if (not isinstance(request, dict) or set(request) != {'action', 'epoch', 'options'}
                    or request['action'] not in ACTIONS or type(request['epoch']) is not int
                    or request['epoch'] < 1 or not isinstance(request['options'], dict)):
                raise ValueError('invalid PD control operation')
            if closing or active.locked():
                raise RuntimeError('another PD control operation is active or the socket is closing')
            async with active:
                result = await control('pd_1c_transition', request['action'], request['epoch'], request['options'])
            reply = dict(ok=True, receipt=result)
        except Exception as error:
            reply = dict(ok=False, error=f'{type(error).__name__}: {error}')
        try:
            writer.write(json.dumps(reply).encode() + b'\n')
            await writer.drain()
        except ConnectionError:
            pass
        finally:
            writer.close()
            try:
                await writer.wait_closed()
            except ConnectionError:
                pass

    server = await asyncio.start_unix_server(connection, path=path, limit=LIMIT)
    try:
        path.chmod(0o600)
        yield
    finally:
        closing = True
        server.close()
        await server.wait_closed()
        async with active:
            path.unlink(missing_ok=True)


def call(path, action, epoch, options, timeout):
    # 控制器超时不取消引擎事务。调用方应保持路由关闭并保存超时证据。
    with socket.socket(socket.AF_UNIX) as conn:
        conn.settimeout(timeout)
        # Linux Unix socket paths have a 107-byte limit. Anchor the same directory by fd.
        parent = os.open(os.path.dirname(path), os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            conn.connect(f'/proc/self/fd/{parent}/{os.path.basename(path)}')
        finally:
            os.close(parent)
        request = dict(action=action, epoch=epoch, options=options)
        conn.sendall(json.dumps(request).encode() + b'\n')
        with conn.makefile('rb') as stream:
            return json.loads(stream.readline())
