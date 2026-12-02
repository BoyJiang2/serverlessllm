# Step 1B · MultiConnector backport

The Step 1B P worker mounts `multi_connector.py` read-only at `/opt/sllm-v4/lib/python3.12/site-packages/vllm/distributed/kv_transfer/kv_connector/v1/multi_connector.py` in image `sha256:7d6a368950d1685904baf87e86a2aa7f367c381901cf4a475936d03f2674ad6d`. The source extracted from this image has SHA-256 `bd7e831f37fed04965d2ba3d0a7bd0cecb662b960833823f4f884f202e4c9fb4`. The overlay SHA-256 is `f241cd816997a2a2865711fe956b59af93e90a1768969cda2eef6b703bda35ca`.

- For the historical 0.5.5 client, bind both @@VOLUME_1@@@@ACCOUNT_SUFFIX@@/lmcache055-v11hma-site and its dependency site @@VOLUME_1@@@@ACCOUNT_SUFFIX@@/lmcache-site read-only. Put the 0.5.5 site first in PYTHONPATH. The actual no-GPU image import and child config resolution passed with both sites. The 0.5.5 overlay alone lacked sortedcontainers.
- P uses `MultiConnector` with `NixlConnector` followed by `LMCacheMPConnector`, with `engine_id` on the outer config only. The frozen engine passes the outer `engine_id` to each child. Kimi uses one logical KV group, so P uses `--disable-hybrid-kv-cache-manager` with the vLLM 0.20.1 MultiConnector.
- P's request has `do_remote_decode=true`. Nixl contributes no incoming tokens for this request, so an LMCache hit can supply the prompt prefix. During completion, Nixl independently returns the producer ID and remote blocks so D can pull. D keeps its Step 1A Nixl-only configuration and a fail-closed transfer policy.
- Omit the `cached_token_stats` field from P's `kv_transfer_params`. It causes LMCache to emit a competing completion metadata dictionary, which the frozen MultiConnector rejects. Use the LMCache server evidence for observed Host writes and reads.
- The backport forwards actual allocated blocks to both children. Only the selected child receives a nonzero external token count. Both historical LMCache modules explicitly gate retrieve by that count. A Nixl D-side zero-token update posts a producer notification with empty destination blocks.

Reproduce the CPU contract on @@P_HOST@@ with the three files extracted from the frozen image into `SOURCE` (the frozen scheduler is `nixl/scheduler.py`).

```bash
python3 -B @@PROJECTS_ROOT@@/pd-1p1d-baselines/phase1b-overlay/build_multi_connector.py \
  --original "$SOURCE/multi_connector.py" --nixl-scheduler "$SOURCE/nixl/scheduler.py" \
  --lmcache @@VOLUME_1@@@@ACCOUNT_SUFFIX@@/lmcache055-v11hma-site/lmcache/integration/vllm/lmcache_mp_connector.py \
  --lmcache @@VOLUME_1@@@@ACCOUNT_SUFFIX@@/lmcache056-v11hma.huKXH4/lmcache/integration/vllm/lmcache_mp_connector.py \
  --output @@PROJECTS_ROOT@@/pd-1p1d-baselines/phase1b-overlay/multi_connector.py
```

The CPU matrix covers cold and competing hits, actual child method guards, route metadata, and async cleanup tracking. The real Step 1B acceptance remains a 384 GiB Host pool plus observed 512-token Host writes and reads, real P-to-D reception, and a correct routed response.

[vLLM upstream allocation change](https://github.com/vllm-project/vllm/pull/46865/files) · [LMCache zero-token contract discussion](https://github.com/LMCache/LMCache/pull/4762)
