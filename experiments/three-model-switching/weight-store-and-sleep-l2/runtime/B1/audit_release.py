"""Find a measured common 16-GPU zero-memory window on two nodes."""

import json
import sys
from pathlib import Path


def zero_windows(path):
    spans = []
    current = None
    last = 0
    for row in path.read_text().splitlines():
        raw_ns, raw_values = row.split()
        ns = int(raw_ns)
        values = [int(x) for x in raw_values.split(",")]
        if ns <= last or len(values) != 8:
            raise ValueError(f"Invalid release sample in {path}")
        if any(values):
            current = None
        elif current is None or ns - last > 2_500_000_000:
            current = [ns, ns, 1]
            spans.append(current)
        else:
            current[1] = ns
            current[2] += 1
        last = ns
    return spans


def audit(prefill, decode):
    p, d = zero_windows(prefill), zero_windows(decode)
    matches = [(min(a[1], b[1]) - max(a[0], b[0]), a, b)
               for a in p for b in d
               if min(a[1], b[1]) >= max(a[0], b[0])]
    overlap, pa, da = max(matches, default=(0, None, None))
    return dict(p_zero_intervals=p, d_zero_intervals=d,
                selected=dict(P=pa, D=da), common_zero_seconds=overlap / 1e9,
                passed=overlap >= 60_000_000_000 and min(pa[2], da[2]) >= 50)


if __name__ == "__main__":
    receipt = audit(*map(Path, sys.argv[1:]))
    print(json.dumps(receipt))
    raise SystemExit(0 if receipt["passed"] else 1)
