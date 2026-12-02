---
name: sllm-v7-reproduction
description: Verify, prepare, or replay the published SLLM v7 three-model 1P+1D B1 and B2 local-NVMe 813 GiB benchmark or inspect its five-tier memory-pool ablation. Use for offline evidence validation, P/D plan materialization, exact overlay and image checks, and controlled GPU reproduction on a new pair of hosts.
---

# SLLM v7 1P+1D reproduction

Use this skill together with a checkout of [BoyJiang2/serverlessllm](https://github.com/BoyJiang2/serverlessllm), branch `v11-evidence-20261111`. Pin the full checkout SHA in every report. The historical data release is `3dbf87f372df7c7cf997d583db0fd556edb7f445`. Use a checkout that contains this skill and the reproduction directory for the steps below.

1. Confirm whether the user wants evidence review, replay preparation, or a live replay. Start with offline validation from the repository root.

   ```bash
   python -B v11/v7-nvme/reproduce/check_bundle.py verify
   ```

2. Read [the reproduction instructions](../../v11/v7-nvme/reproduce/README.md) and the manifest. For the requested B1 or B2 sequence, generate bindings for both P and D. Fill them locally and use `materialize` to generate two role plans. Check weights, tokenizer revision, engine options, exact image IDs, runner mounts, and role-specific overlay hashes. Mark each missing dependency explicitly. Follow the image acquisition prerequisites in the instructions.
3. For a GPU replay, first confirm the user requested actual hardware use and the selected pair of hosts is available. Validate the two fixed images and imports with devices hidden, then verify the topology, release gate and workload admission. Use fresh run IDs. Record any deviations from the archived plans, request-linked KV transfer, gold response, switching timings and at least 60 seconds of common release. Treat configuration and CPU checks as preparation.
4. Use [the ablation directory](../../v11/v7-extreme/README.md) for pool-size experiments. Record the tier, actual pool bytes and release outcome. Use only the accepted tiers for comparisons.

Report the GitHub commit and artifact paths, experiment and run IDs, valid counts, the specific check that passed, and any blocked step. Archived results and newly measured results have distinct run IDs.
