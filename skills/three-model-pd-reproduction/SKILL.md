---
name: three-model-pd-reproduction
description: Verify, prepare, or replay the published SLLM three-model 1P+1D B1 and B2 local-NVMe 813 GiB benchmark or inspect its five-tier memory-pool ablation. Use for offline evidence validation, P/D plan materialization, exact overlay and image checks, and controlled GPU reproduction on a new pair of hosts.
---

# Three-model 1P+1D reproduction

Use this skill together with a checkout of [BoyJiang2/serverlessllm](https://github.com/BoyJiang2/serverlessllm), branch `main`. Pin the full checkout SHA in every report. The historical data release is `3dbf87f372df7c7cf997d583db0fd556edb7f445`. Use a checkout that contains this skill and the reproduction directory for the steps below.

1. Confirm whether the user wants evidence review, replay preparation, or a live replay. Start with offline validation from the repository root.

   ```bash
   python -B experiments/three-model-switching/weight-store-and-sleep-l2/reproduce/check_bundle.py verify
   ```

2. Read [the reproduction instructions](../../experiments/three-model-switching/weight-store-and-sleep-l2/reproduce/README.md) and the manifest. For the requested B1 or B2 sequence, generate bindings for both P and D. Fill them locally and use `materialize` to generate two role plans. Check weights, tokenizer revision, engine options, exact image IDs, runner mounts, and role-specific overlay hashes. Mark each missing dependency explicitly. Use [the two-host environment guide](../../experiments/three-model-switching/weight-store-and-sleep-l2/runtime/README.md) to stage the real runner sources, verify the fixed image archives, and check device-hidden imports.
3. For a GPU replay, first confirm the user requested actual hardware use and the selected pair of hosts is available. Validate the two fixed images and imports with devices hidden, then verify the topology, release gate and workload admission. Use fresh run IDs. Record any deviations from the archived plans, request-linked KV transfer, gold response, switching timings and at least 60 seconds of common release. Treat configuration and CPU checks as preparation.
4. Use [the ablation directory](../../experiments/three-model-switching/memory-pool-ablation/README.md) for pool-size experiments. Record the tier, actual pool bytes and release outcome. Use only the accepted tiers for comparisons.

Report the GitHub commit and artifact paths, experiment and run IDs, valid counts, the specific check that passed, and any blocked step. Archived results and newly measured results have distinct run IDs.
