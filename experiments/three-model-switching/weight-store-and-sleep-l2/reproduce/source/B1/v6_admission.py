"""Build v6 GPU admission evidence after the Prism handoff."""
from argparse import ArgumentParser
import json
from pathlib import Path
import re
import socket
import subprocess
import time

from v6_local_worker import HANDOFF, gated, save
from v6_plan import IP, MATRIX, NODES, RUN, digest, read
from v6_round import both, cmd, insist
from v6_worker_command import UUID
from v7_phase_a import B1_PLAN_RE, locked_b2_sequence


def takeover(explicit):
    if explicit:
        return dict(handoff='explicit_user_handoff',handoff_message=explicit)
    if not HANDOFF.is_file():
        raise PermissionError('Prism handoff or recorded user release is required')
    receipt=read(HANDOFF)
    if not isinstance(receipt,dict) or not receipt:
        raise ValueError('Prism handoff receipt must be a nonempty JSON object')
    return dict(handoff='prism',handoff_sha256=digest(HANDOFF))


def decode_snapshot(gpus, apps):
    rows=[]
    for line in gpus.splitlines():
        index,uuid,model,used=(x.strip() for x in line.split(','))
        rows.append(dict(index=int(index),uuid=uuid,model=model,memory_mib=int(used)))
    rows.sort(key=lambda r:r['index'])
    uuids=[r['uuid'] for r in rows]
    if ([r['index'] for r in rows]!=list(range(8)) or len(set(uuids))!=8
            or any(not re.fullmatch(UUID,r['uuid']) or not re.search(r'\bH20\b',r['model'])
                   or r['memory_mib']!=0 for r in rows)
            or apps.strip()):
        raise ValueError('expected eight idle H20 devices and no compute processes')
    return rows


def node_snapshot(role, booking):
    started=time.time_ns()
    prefix=['nvidia-smi']
    suffix=['--format=csv,noheader,nounits']
    gpus=subprocess.check_output(cmd(role,[*prefix,'--query-gpu=index,uuid,name,memory.used',*suffix]),text=True,timeout=8)
    apps=subprocess.check_output(cmd(role,[*prefix,'--query-compute-apps=pid',*suffix]),text=True,timeout=8)
    rows=decode_snapshot(gpus,apps)
    uuids=[r['uuid'] for r in rows]
    if set(uuids)!=set(booking['gpu_uuids']):
        raise ValueError(f'{role} observed GPUs differ from the booking')
    return dict(ok=True,started_wall_ns=started,finished_wall_ns=time.time_ns(),gpus=rows,
                raw_gpus=gpus,raw_compute_apps=apps)


def build(run_id, booking, deadline_wall, notice_ref, handoff_message=None, *, v7_b2_config=None, v7_b1_config=None):
    if (v7_b2_config is not None) != (locked_b2_sequence(run_id) is not None):
        raise ValueError('formal v7 B2 admission requires its configuration lock')
    if (v7_b1_config is not None) != bool(B1_PLAN_RE.fullmatch(run_id)):
        raise ValueError('formal v7 B1 admission requires the same lock and the B2 handoff')
    if not re.fullmatch(RUN,run_id) or not isinstance(notice_ref,str) or not notice_ref.strip():
        raise ValueError('valid run and recorded prior occupancy notice are required')
    release=takeover(handoff_message)
    if set(booking)!=set(IP):
        raise ValueError('provide bookings for P and D')
    now=time.time()
    release_seconds=420 if v7_b1_config is not None else 120
    for role,node in booking.items():
        if (node['ip']!=IP[role] or not node['booking_id'] or len(set(node['gpu_uuids']))!=8
                or not node['booking_start_wall']<=now<deadline_wall
                or deadline_wall+release_seconds>node['booking_end_wall']):
            raise ValueError(f'{role} booking does not cover the run and required release observation')
    snapshots=insist(both(lambda r:node_snapshot(r,booking[r])))
    nodes={}
    for role,row in snapshots.items():
        uuids=[gpu['uuid'] for gpu in row['gpus']]
        nodes[role]=booking[role]|dict(gpu_uuids=uuids,initial_memory_mib=[0]*8,initial_compute_pids=[])
    if set(nodes['P']['gpu_uuids']) & set(nodes['D']['gpu_uuids']):
        raise ValueError('P and D returned overlapping GPU UUIDs')
    admission=dict(protocol='v6',run_id=run_id,matrix_sha256=digest(MATRIX),**release,
                   user_notified_before_gpu=True,occupancy_notice_ref=notice_ref,
                   deadline_wall=deadline_wall,nodes=nodes,snapshots=snapshots)
    if v7_b2_config is not None:
        admission['v7_b2_config']=v7_b2_config
    if v7_b1_config is not None:
        admission['v7_b1_config']=v7_b1_config
    gated(admission,run_id,'P')
    return admission


def main():
    cli=ArgumentParser(description=__doc__)
    cli.add_argument('run_id')
    cli.add_argument('--bookings',type=Path,required=True,help='two node bookings already confirmed through the booking service')
    cli.add_argument('--deadline-wall',type=int,required=True)
    cli.add_argument('--notified-ref',required=True)
    cli.add_argument('--explicit-handoff-ref')
    cli.add_argument('--v7-b2-config',type=Path)
    cli.add_argument('--v7-b1-config',type=Path)
    cli.add_argument('--out',type=Path,required=True)
    a=cli.parse_args()
    if NODES[socket.gethostname().split('.')[0]]!='P':
        cli.error('run GPU admission from P')
    if a.out.exists():
        cli.error('output receipt already exists')
    config=read(a.v7_b2_config) if a.v7_b2_config is not None else None
    b1=read(a.v7_b1_config) if a.v7_b1_config is not None else None
    data=build(a.run_id,read(a.bookings),a.deadline_wall,a.notified_ref,a.explicit_handoff_ref,
               v7_b2_config=config,v7_b1_config=b1)
    save(a.out,data)
    print(json.dumps(dict(passed=True,run_id=a.run_id,receipt=str(a.out))))


if __name__=='__main__':
    main()
