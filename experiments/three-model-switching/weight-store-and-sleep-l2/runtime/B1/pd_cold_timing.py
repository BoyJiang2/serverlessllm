"""Cold Worker host-boundary timing without a GPU dependency in the reader."""
from contextlib import contextmanager
import json
import os
from pathlib import Path
import time


PHASES = ('weights', 'gpu_kv_alloc')
RANKS = tuple(range(8))
SCHEMA = 'v6-cold-timing'
CLOCK = 'CLOCK_MONOTONIC'
OUTPUT = Path('/output/cold-timings')
GPU_PROBE_OUTPUT = Path('/output/gpu-probe-timings')


@contextmanager
def measure(phase, rank, engine_id, directory=OUTPUT):
    if phase not in (*PHASES, 'gpu_memory_probe') or type(rank) is not int or rank not in RANKS or not engine_id:
        raise ValueError('invalid TP8 cold timing identity')
    directory.mkdir(exist_ok=True)
    identity = dict(schema=SCHEMA, clock=CLOCK, phase=phase, rank=rank, engine_id=engine_id,
                    pid=os.getpid(), boot_id=Path('/proc/sys/kernel/random/boot_id').read_text().strip())
    with (directory/f'rank-{rank}.jsonl').open('a') as stream:
        def write(event, ns):
            stream.write(json.dumps(dict(identity, event=event, ns=ns))+'\n')
            stream.flush()

        write('begin', time.monotonic_ns())
        try:
            yield
        except BaseException:
            write('failed', time.monotonic_ns())
            raise
        else:
            write('end', time.monotonic_ns())


def read_timings(directory: Path, phases=PHASES):
    names = {f'rank-{rank}.jsonl' for rank in RANKS}
    if {p.name for p in directory.glob('rank-*.jsonl')} != names:
        raise ValueError('cold timings require the exact eight rank files')
    identity = None
    rank_rows = {phase: [] for phase in phases}
    expected_order = [(phase, event) for phase in phases for event in ('begin', 'end')]
    for rank in RANKS:
        rows = [json.loads(line) for line in (directory/f'rank-{rank}.jsonl').read_text().splitlines()]
        pid = rows[0]['pid'] if rows else None
        if ([(r['phase'],r['event']) for r in rows] != expected_order
                or type(pid) is not int or pid <= 0):
            raise ValueError(f'rank {rank} is missing a successful cold timing interval')
        for row in rows:
            observed = row['engine_id'], row['boot_id']
            if identity is None:
                identity = observed
            if (observed != identity or not all(isinstance(s, str) and s for s in observed)
                    or row['schema'] != SCHEMA or row['clock'] != CLOCK
                    or type(row['rank']) is not int or row['rank'] != rank or row['pid'] != pid
                    or type(row['ns']) is not int or row['ns'] <= 0):
                raise ValueError(f'rank {rank} changed timing identity')
        ns = [row['ns'] for row in rows]
        if ns != sorted(ns):
            raise ValueError(f'rank {rank} crossed timing boundaries')
        for n, phase in enumerate(phases):
            begin,end = ns[2*n:2*n+2]
            rank_rows[phase].append(dict(rank=rank,pid=pid,begin_ns=begin,end_ns=end,elapsed_s=(end-begin)/1e9))

    phases = {}
    for phase, ranks in rank_rows.items():
        if len({r['pid'] for r in ranks}) != len(RANKS):
            raise ValueError(f'{phase} reuses a worker PID across TP ranks')
        begin=min(r['begin_ns'] for r in ranks)
        end=max(r['end_ns'] for r in ranks)
        phases[phase] = dict(begin_ns=begin,end_ns=end,elapsed_s=(end-begin)/1e9,
                             rank_max_s=max(r['elapsed_s'] for r in ranks), ranks=ranks)
    if {'weights', 'gpu_kv_alloc'} <= phases.keys() and phases['weights']['end_ns'] > phases['gpu_kv_alloc']['begin_ns']:
        raise ValueError('KV allocation started before the weights barrier')
    return dict(schema=SCHEMA,clock=CLOCK,engine_id=identity[0],boot_id=identity[1],phases=phases)
