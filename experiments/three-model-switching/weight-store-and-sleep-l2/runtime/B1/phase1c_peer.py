"""Local socket client and D-side SSH adapter for the 1C coordinator."""
import argparse
import json
from pathlib import Path
import shlex
import subprocess
import sys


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
    process = subprocess.run(
        ['ssh', '-T', '-o', 'BatchMode=yes', '-o', 'StrictHostKeyChecking=yes',
         '-o', 'ConnectTimeout=7', '-o', 'ServerAliveInterval=5', '-o', 'ServerAliveCountMax=2',
         '@@D_ADDRESS@@', command],
        input=json.dumps(dict(action=action, epoch=epoch, options=options, timeout=timeout)),
        text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=timeout,
    )
    if process.returncode:
        return dict(ok=False, error='D-side control transport failed',
                    exit_code=process.returncode, stdout=process.stdout, stderr=process.stderr)
    try:
        return json.loads(process.stdout)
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
