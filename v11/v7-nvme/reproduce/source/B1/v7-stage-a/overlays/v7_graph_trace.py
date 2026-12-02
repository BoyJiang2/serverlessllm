"""Capture host-side CUDA Graph calls for an explicitly instrumented Worker."""
from functools import wraps
import itertools
import json
from pathlib import Path
import time


def verify_request(route, ranks, clock_samples):
    """Join Decode graph replays to one isolated Router request."""
    sent, ready, returned = route
    if not (sent["monotonic_ns"] <= ready["monotonic_ns"] < returned["monotonic_ns"]
            and len({event["request_id"] for event in route}) == 1):
        raise ValueError("graph request lacks ordered Router endpoints")
    before, after = clock_samples
    if not (before["p_before_ns"] <= before["p_after_ns"] <= sent["monotonic_ns"]
            < returned["monotonic_ns"] <= after["p_before_ns"] <= after["p_after_ns"]
            and before["d_ns"] < after["d_ns"]):
        raise ValueError("Decode clock samples do not bracket this request")
    low = min(s["d_ns"] - s["p_after_ns"] for s in clock_samples)
    high = max(s["d_ns"] - s["p_before_ns"] for s in clock_samples)
    if set(ranks) != set(range(8)):
        raise ValueError("Decode graph trace must cover eight ranks")
    counts = {}
    for rank, events in ranks.items():
        captured = {}
        count = 0
        for row in events:
            begin, end = row["begin_monotonic_ns"], row["end_monotonic_ns"]
            generation = row["graph_generation"]
            if row["rank"] != rank or not 0 < begin <= end:
                raise ValueError("Decode graph event identity or timestamps differ")
            if row["event"] == "capture":
                captured[generation] = end
            elif row["event"] == "replay" and generation in captured and captured[generation] <= begin:
                if ready["monotonic_ns"] <= begin - high and end - low <= returned["monotonic_ns"]:
                    count += 1
        counts[rank] = count
    return dict(request_id=sent["request_id"], passed=all(counts.values()), captured_replays_by_rank=counts,
                d_minus_p_bounds_ns=[low, high], observation="host_cuda_graph_calls")


def install(graph_class, output, *, rank, clock=time.monotonic_ns):
    """Wrap the existing Python shim without synchronizing a GPU."""
    if getattr(graph_class, "_pd_v7_trace_installed", False):
        raise ValueError("one CUDA Graph trace per Worker process")
    begin_native, end_native, replay_native = (
        graph_class.capture_begin, graph_class.capture_end, graph_class.replay)
    serial = itertools.count()
    captures = {}

    def event(kind, generation, ns0, ns1):
        with Path(output).open("a", encoding="utf-8") as f:
            f.write(json.dumps(dict(event=kind, graph_generation=generation, rank=rank,
                                    begin_monotonic_ns=ns0, end_monotonic_ns=ns1,
                                    end_wall_ns=time.time_ns())) + "\n")

    @wraps(begin_native)
    def begin(self, *args, **kwargs):
        stamp = clock()
        result = begin_native(self, *args, **kwargs)
        captures[id(self)] = (next(serial), stamp)
        return result

    @wraps(end_native)
    def end(self, *args, **kwargs):
        result = end_native(self, *args, **kwargs)
        found = captures.get(id(self))
        if found is not None:
            event("capture", *found, clock())
        return result

    @wraps(replay_native)
    def replay(self, *args, **kwargs):
        stamp = clock()
        result = replay_native(self, *args, **kwargs)
        found = captures.get(id(self))
        event("replay", found[0] if found is not None else None, stamp, clock())
        return result

    graph_class.capture_begin = begin
    graph_class.capture_end = end
    graph_class.replay = replay
    graph_class._pd_v7_trace_installed = True

