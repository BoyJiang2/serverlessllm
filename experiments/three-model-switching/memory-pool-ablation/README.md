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


## Recompute and prepare a rerun

Recompute the released Tier 01/02 switch medians from the checked-in, hash-verified receipts. Tier 03–05 stay unqualified, with null timing summaries.

```bash
base=experiments/three-model-switching/memory-pool-ablation
python -B "$base/recompute_extreme.py" "$base" /tmp/sllm-extreme-published --published
```

Full recomputation takes the raw attempts, stage receipts and all five accepted round pointers. The public projection above runs locally. Full recomputation uses `SLLM_EXT_D_SSH` for D-side raw evidence. [Ablation protocol](EXTREME-TIERS-SPEC.md)

For an authorized live rerun, reuse the B1/B2 sealed NVMe parent runtime snapshots matching the SHA-256 pins in `prepare_extreme.py`. Provide the exact parent LMCache bind as `--original-lmcache`. Stage the requested tier, run `preflight.py` on each role with the corresponding weight receipt, then use `check_images_cpu.py` before dispatch. The reference controller requires a site-local `device-template.json` with each role's management IP and eight GPU UUIDs. Supply `SLLM_EXT_P_HOST`, `SLLM_EXT_P_SSH`, `SLLM_EXT_P_RESOURCE`, `SLLM_EXT_D_RESOURCE`, `SLLM_EXT_REMOTE_ROOT`, `SLLM_EXT_BOOKING_CLIENT` and `SLLM_EXT_BOOKING_ACCOUNT` from the confirmed site. The bootstrap uses the open repository's v7 controller sources alongside the site-local snapshots and receipts. The public runtime stage alone does not recreate the historical parent manifests.

`launch_extreme.py --observe` obtains one live booking readback. The dispatch entry keeps the booking, prior-tier, resource and release gates. Use the user-confirmation gate in the [baseline guide](../weight-store-and-sleep-l2/reproduce/README.md) before preparing site files. Use `next_tier.py` only when a reduction is supported by its archived memory incident. The Linux CPU contract test takes an already staged tier runtime. No Tier 03–05 GPU acceptance is claimed.
