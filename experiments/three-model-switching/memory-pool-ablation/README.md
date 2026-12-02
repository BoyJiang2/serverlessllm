# v7 two-node five-tier pool ablation

This directory covers the pool-size experiments. The [813 GiB baseline](../weight-store-and-sleep-l2/reproduce/README.md) has its own data and acceptance. Every ablation tier uses Kimi → V4 → GLM → Kimi → GLM → V4 → Kimi. Capacities are GiB. Decode Host KV is 0 in every tier.

Tier 01 (B1-MIN) and Tier 02 (B1-MAX-KV) each use 864 GiB of Store on both Prefill and Decode. Tier 01 uses 256 GiB of Prefill Host KV, and Tier 02 uses 853 GiB. All seven stages passed acceptance in each tier. [Tier 01 receipt](evidence/group-01.json) · [Tier 02 receipt](evidence/group-02.json)

Tier 03 (B1-MAX-STORE) increases Store to 1,408 GiB on Prefill and 1,600 GiB on Decode, with 256 GiB of Prefill Host KV. Full-round acceptance is pending.

Tier 04 (B2-MIN-KV) and Tier 05 (B2-MAX-KV) use 0 GiB of Store on both roles and 256 GiB and 1,600 GiB of Prefill Host KV, respectively. Both currently have protocols only.

Tier 03 attempt `PD-V6-B1-V7C-EXT-03-20261201T193028Z` completed all seven segments and timed out awaiting Store exit at the end. It contributes no accepted segments. Each published accepted receipt records the source result digest, per-role timings, observed Store and KV counters, release duration and run identity. It is a projection of the source result. See [status.json](status.json) for file digests.

`tiers.py` implements the frozen capacities and evidence-based reduction rules. `accept_extreme.py` and `observe_target.py` are the corresponding native-stage source references and depend on the verified runner environment. Run the portable evidence check from the repository root:

```bash
python -B experiments/three-model-switching/weight-store-and-sleep-l2/reproduce/check_bundle.py verify
```
