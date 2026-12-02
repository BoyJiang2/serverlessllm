"""Local socket client and D-side SSH adapter for the 1C coordinator."""
import argparse
import json
from pathlib import Path
import shlex
import subprocess
import sys
import time


ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT / 'phase1c-overlay'))
from pd_1c_control_socket import call


def peer_call(prefill_socket, decode_socket, role, action, epoch, options, timeout):
    if role == 'P':
        return call(prefill_socket, action, epoch, options, timeout)
    if role != 'D':
        raise ValueError(f'unknown PD role: {role}')
    # Only the fixed peer and private Unix socket transport are reachable.
    command = shlex.join(['python3', '-B', str(ROOT / Path(__file__).name), str(decode_socket)])
    deadline = time.monotonic() + timeout
    ssh_argv = ['ssh', '-T', '-o', 'BatchMode=yes', '-o', 'StrictHostKeyChecking=yes',
         '-o', 'ConnectTimeout=7', '-o', 'ServerAliveInterval=5', '-o', 'ServerAliveCountMax=2',
         '@@D_ADDRESS@@', command]
    # 仅在 TCP 连接超时时重试，避免重复执行状态不明的远端操作。
    for attempt in range(2):
        remaining = max(0.001, deadline - time.monotonic())
        process = subprocess.run(ssh_argv, input=json.dumps(dict(action=action, epoch=epoch, options=options, timeout=remaining)),
                                 text=True, capture_output=True, timeout=remaining)
        preconnect_timeout = (process.returncode == 255 and not process.stdout
                              and process.stderr.strip() == 'Connection to @@D_ADDRESS@@ port 22 timed out')
        if not preconnect_timeout or deadline - time.monotonic() <= 1:
            break
    if process.returncode:
        return dict(ok=False, error='D-side control transport failed',
                    exit_code=process.returncode, stdout=process.stdout, stderr=process.stderr)
    try:
        reply = json.loads(process.stdout)
        if attempt:
            reply['ssh_connect_retries'] = attempt
        return reply
    except ValueError:
        return dict(ok=False, error='D-side control did not return JSON',
                    stdout=process.stdout, stderr=process.stderr)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('socket', type=Path)
    args = parser.parse_args()
    try:
        reply = call(args.socket, **json.load(sys.stdin))
    except Exception as error:
        reply = dict(ok=False, error=f'{type(error).__name__}: {error}')
    print(json.dumps(reply))


if __name__ == '__main__':
    main()
