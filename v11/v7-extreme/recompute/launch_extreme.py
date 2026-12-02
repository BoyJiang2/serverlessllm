"""Read the live booking API and submit exactly one 1P+1D EXT group."""
from argparse import ArgumentParser
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import shlex
import subprocess
import sys
import time

from tiers import TIERS, tier

REMOTE = '/home/boyjiang/pd-1p1d-baselines/pd-v7-extreme-tiers'
NODES = ('h20/qjhs002', 'h20/qjhs003')


def observe(group, next_holder=None):
    helper = Path.home()/'.codex/skills/gputime-booking-agent/scripts/gputime_agent.py'
    raw = subprocess.check_output([sys.executable,'-B',helper,'snapshot'],
                                  env=dict(os.environ,PYTHONIOENCODING='utf-8'), timeout=45)
    now = time.time_ns()//1_000_000
    rows = [{key: r.get(key) for key in ('id','resource_id','user','kind','start_ms','end_ms')}
            for r in json.loads(raw)['bookings'] if r['resource_id'] in NODES and r['user'] in ('boyjiang',next_holder)
            and r.get('kind') in (None,'gpu') and r['end_ms']>now]
    stamp = datetime.fromtimestamp(now/1000,timezone.utc).strftime('%Y%m%dT%H%M%SZ')
    return dict(run_id=tier(group)['run_prefix']+stamp,observed_ms=now,bookings=rows)


def main():
    parser = ArgumentParser(description=__doc__)
    parser.add_argument('group', choices=TIERS)
    parser.add_argument('--runtime', help='group-local directory for a verified retry or downshift')
    parser.add_argument('--cpu-receipts', help='receipt directory for that downshift')
    parser.add_argument('--cold-model', choices=('G','D'), help='independent one-segment cold start')
    parser.add_argument('--next-holder', help='exact next account confirmed in the user handoff')
    parser.add_argument('--user-attestation', help='original handoff confirmation from the user')
    parent = parser.add_mutually_exclusive_group()
    parent.add_argument('--resume-handoff-from', help='failed attempt that recorded the same handoff')
    parent.add_argument('--continue-handoff-from', help='accepted B1-MIN run in the same borrowed window')
    parent.add_argument('--current-handoff', action='store_true', help='explicit handoff from the current booking holder for group 03')
    modes = parser.add_mutually_exclusive_group(required=True)
    modes.add_argument('--observe', action='store_true')
    modes.add_argument('--prior-notice', help='reference to the actual user-facing GPU dispatch notice')
    args = parser.parse_args()
    if bool(args.next_holder)!=bool(args.user_attestation):
        parser.error('--next-holder and --user-attestation must be provided together')
    if (args.resume_handoff_from or args.continue_handoff_from or args.current_handoff) and not args.next_holder:
        parser.error('the selected handoff requires the holder and user confirmation')
    data = observe(args.group,args.next_holder)
    if args.cold_model:
        data['cold_start_model'] = args.cold_model
    if args.next_holder:
        data['next_holder_handoff'] = dict(next_holder=args.next_holder,user_attestation=args.user_attestation)
        if args.resume_handoff_from:
            data['next_holder_handoff']['prior_run_id'] = args.resume_handoff_from
        if args.continue_handoff_from:
            data['next_holder_handoff']['accepted_run_id'] = args.continue_handoff_from
        if args.current_handoff:
            data['next_holder_handoff']['current_holder'] = True
    if args.observe:
        print(json.dumps(data))
        return
    case = f'{args.group}-{args.cold_model}'
    runtime = args.runtime or (f'runtime/cold/{case}' if args.cold_model else f'runtime/{args.group}')
    cpu_receipts = args.cpu_receipts or (f'receipts/cold-starts/preflight-r2/{case}' if args.cold_model else None)
    entry = ['python3','-B','dispatch_extreme.py',runtime,'/dev/stdin','--prior-notice',args.prior_notice,'--detach']
    if cpu_receipts:
        entry.extend(['--cpu-receipts',cpu_receipts])
    cmd = 'cd '+shlex.quote(REMOTE)+' && exec '+shlex.join(entry)
    subprocess.run(['ssh','-o','BatchMode=yes','-o','ConnectTimeout=10','qjhs003',cmd],
                   input=json.dumps(data).encode(),check=True,timeout=30)


if __name__ == '__main__':
    main()
