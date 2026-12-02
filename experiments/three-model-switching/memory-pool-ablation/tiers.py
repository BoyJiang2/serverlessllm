"""Frozen EXT pool geometry and the only permitted reductions after a measured incident."""
import re

SEQUENCE = "KDGKGDK"
SPEC_SHA256 = "be158df9e2082b3e4c1e6d9bd772685b373d2d3af20918174e30192e06715762"
TIERS = {
    "01": ("B1-MIN", 864, 864, 256),
    "02": ("B1-MAX-KV", 864, 864, 853),
    "03": ("B1-MAX-STORE", 1408, 1600, 256),
    "04": ("B2-MIN-KV", 0, 0, 256),
    "05": ("B2-MAX-KV", 0, 0, 1600),
}


def tier(group, attempts=()):
    name, p, d, kv = TIERS[group]
    baseline = name[:2]
    pools = {"store": {"P": p, "D": d}, "host_kv": {"P": kv, "D": 0}}
    prefix = f"PD-V6-{baseline}-{'V7C' if baseline == 'B1' else 'V7B'}-EXT-{group}-"
    seen = set()
    for item in attempts:
        run, role, step = (item[key] for key in ("run_id", "role", "decrease_gib"))
        if (not re.fullmatch(re.escape(prefix) + r"\d{8}T\d{6}Z", run) or (run, role) in seen
                or type(step) is not int or not re.fullmatch(r"[0-9a-f]{64}", item["receipt_sha256"])
                or item["incident"] not in {"memavailable_below_50_gib", "oom"}):
            raise ValueError("reduction needs a distinct observed memory incident on this tier")
        if group == "02" and role == "P" and 10 <= step <= 20:
            pools["host_kv"][role] -= step
        elif group == "03" and role in {"P", "D"} and 16 <= step <= 32:
            pools["store"][role] -= step
        elif group == "05" and role == "P" and step == 32:
            pools["host_kv"][role] -= step
        else:
            raise ValueError("the tier does not allow this node or reduction")
        seen.add((run, role))
    if pools["host_kv"]["P"] <= 0 or baseline == "B1" and min(pools["store"].values()) <= 0:
        raise ValueError("pool capacities must remain positive on configured nodes")
    return dict(group=group, name=name, baseline=baseline, run_prefix=prefix,
                spec_sha256=SPEC_SHA256, adjustments=list(attempts), **pools)
