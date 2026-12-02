# v7 two-node five-tier pool ablation

This directory covers the pool-size experiments. The [813 GiB baseline](../weight-store-and-sleep-l2/reproduce/README.md) has its own data and acceptance. Every ablation tier uses Kimi → V4 → GLM → Kimi → GLM → V4 → Kimi. Capacities are GiB. Decode Host KV is 0 in every tier.

| Tier | Mode | Prefill Store | Decode Store | Prefill Host KV | Evidence |
| --- | --- | ---: | ---: | ---: | --- |
| 01 | B1-MIN | 864 | 864 | 256 | [7/7 accepted](evidence/group-01.json) |
| 02 | B1-MAX-KV | 864 | 864 | 853 | [7/7 accepted](evidence/group-02.json) |
| 03 | B1-MAX-STORE | 1,408 | 1,600 | 256 | Pending full-round acceptance |
| 04 | B2-MIN-KV | 0 | 0 | 256 | Protocol only |
| 05 | B2-MAX-KV | 0 | 0 | 1,600 | Protocol only |

Tier 03 attempt `PD-V6-B1-V7C-EXT-03-20261201T193028Z` completed all seven segments and timed out awaiting Store exit at the end. It contributes no accepted segments. Each published accepted receipt records the source result digest, per-role timings, observed Store and KV counters, release duration and run identity. It is a projection of the source result. See [status.json](status.json) for file digests.

`tiers.py` implements the frozen capacities and evidence-based reduction rules. `accept_extreme.py` and `observe_target.py` are the corresponding native-stage source references and depend on the verified runner environment. Run the portable evidence check from the repository root:

```bash
python -B experiments/three-model-switching/weight-store-and-sleep-l2/reproduce/check_bundle.py verify
```
