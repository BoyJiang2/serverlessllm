# v7 813 GiB local-NVMe reproduction

This bundle records the two-node, one-prefill/one-decode B1 and B2 baselines. Each node used eight H20 GPUs. Each baseline has S1, S2 and S3 at n=1, with one first start and six switches per sequence. The 813 GiB Host KV pool is on P. B1 has an additional 864 GiB weight Store on each node. B2 uses SafeTensors first loads and original-worker Sleep L2 checkpoint reload on revisit. See the [published report](../FINAL-1P1D-S1S2S3-SUMMARY.md) and the [historical evidence index](../evidence-index.json).

## Verify locally

From the repository root, use Python 3.10 or later.

```bash
python -B experiments/three-model-switching/weight-store-and-sleep-l2/reproduce/check_bundle.py verify
python -B experiments/three-model-switching/weight-store-and-sleep-l2/reproduce/check_bundle.py bindings --baseline B2 --sequence S1 --role P > /tmp/b2-s1-p-bindings.json
```

The archived chart can be regenerated from the published CSVs and verified report with Matplotlib 3.10.8. Choose a new output directory. Rendering does not require raw machine logs or GPUs.

```bash
python -B experiments/three-model-switching/weight-store-and-sleep-l2/recompute/render_v7_report.py --plot-from experiments/three-model-switching/weight-store-and-sleep-l2 --out /tmp/sllm-v7-chart
```

The check verifies the published artifact hashes, 12 role plans, 42 baseline segments and 14 accepted ablation segments. For every slot in the binding template, set the local value. Use paths and addresses from your own deployment. Some slots have a bundled source file and its SHA-256 in the manifest. Treat both bindings and rendered plans as local files.

```bash
python -B experiments/three-model-switching/weight-store-and-sleep-l2/reproduce/check_bundle.py materialize --baseline B2 --sequence S1 --role P --bindings /tmp/b2-s1-p-bindings.json --out /tmp/b2-s1-p.json
```

Repeat for D and the intended sequence. This operation renders JSON and makes no Docker, network or GPU calls. Archived source digests and corresponding published plan digests are recorded separately. Each plan retains its observed worker options, environment, mounts, controller step actions and pool sizes. Inspect the exact run and role before comparing configuration. The container-side checkpoint paths and module mount targets are part of the fixed images' interfaces.

## Environment and inputs

Kimi-K2.6 uses vLLM `0.20.1` and checkpoint revision `7eb5002f6aadc958aed6a9177b7ed26bb94011bb`. DeepSeek-V4-Pro uses the same vLLM version with checkpoint revision `b5968e9190ef611bbf34a7229255be88a0e937c1`. Both use the Docker image config ID beginning with `7d6a368950d1`.

GLM-5.3 uses vLLM `0.30.0`, checkpoint revision `aca966e4e02791568aa6a4ced368624b3d897f42` and the Docker image config ID beginning with `d076d77d8dad`.

Use the full config IDs in [manifest.json](manifest.json). The original images are custom builds with restricted distribution. Obtain the image archive or a registry reference and manifest digest from an authorized distributor, then verify the local image ID with `docker image inspect --format '{{.Id}}' IMAGE`. The config ID is distinct from the registry manifest digest. The dataset layout, model/tokenizer revision, metadata digests, shard counts and shard size digest are in each plan. Use the corresponding immutable model revision. Verify the Store packs against the matching checkpoint revision and engine overlays before attempting B1. Original dependency mounts include NIXL 0.10.1 and the LMCache 0.5.5 HMA site. A complete verified transitive lock and public retrieval recipe for both custom image bases are still pending.

The archived source map includes the Kimi WNA16 counter/meta repair, the V4 sink-router and scale files, GLM's registration code, and the experimental timing and Store loader overlays. The selection follows the P/D plans. Under `source/mounted/`, the archive retains the mount-specific role variants. The file originally named `kimi_wna16_count_meta.py` is mounted as `meta.py`. Its verified digest and location are in the manifest. `source/shared/glm53_cumem_posix.c` is the available source for the POSIX-export shim. Build an ELF shared library on Linux against the matching CUDA SDK headers with:

```bash
cc -O2 -fPIC -shared -I"${CUDA_HOME}/include" source/shared/glm53_cumem_posix.c -ldl -o glm53_cumem_posix.so
```

Run that command from this directory. Bind the verified artifact to `/joint-cumem.so` or the plan's other declared target. The archived binary digest is recorded. Compiler provenance and byte-identical rebuild have not been established. The C source and build command were not used to requalify the published GPU runs.

Before a real replay, supply the exact external mounts, P/D runner and sidecar environment, their Python/native dependencies, and the two images. Check hardware, local NVMe and headroom, confirm P/D placement and GPU availability, and validate RDMA wiring. Use device-hidden image/import checks before obtaining GPU time. Select the observed role options in the archived plan. Start isolated B2 first if validating both baselines, then B1. Use a fresh run ID for each S1/S2/S3, preserve the first-stage cold-page proof, require the correct full response and request-linked cross-host KV transfer, and retain at least 60 seconds of common 16-GPU release evidence. Validate re-reads and pool hits from byte counters when applicable. A failed or missing check leaves the run unqualified.

## Reproduction coverage

The public checkout supports offline archive validation and portable configuration rendering. It provides the original or selected mounted source files whose hashes could be checked, plus explicit external-bind assumptions. The [two-host environment guide](../runtime/README.md) stages the actual runner source, validates exact local image archives and renders device-hidden import commands. A fresh external end-to-end validation remains open. The private binding layout, image registry endpoint and scheduler integration are supplied by the deployment. The original publication and raw-evidence retention policy are documented in the historical index. [Five-tier ablation](../../memory-pool-ablation/README.md) · [Reproduction skill](../../../../skills/three-model-pd-reproduction/SKILL.md)
