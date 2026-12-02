# 1C EngineCore transition

Kimi TP8 on the fixed vLLM 0.20.1 image
`sha256:7d6a368950d1685904baf87e86a2aa7f367c381901cf4a475936d03f2674ad6d`.
Base `v1/engine/core.py` SHA-256
`e1486de709675fa64109bb79f2b35b19c974b38a8bc2616b5e177ea3ff96c421`.
Patched core SHA-256
`04ecfd5e5742fa2b384ef854d73969897cf523d8620c61d807ba42d0d29e0108`.

The overlay adds one EngineCoreProc utility and its transaction helper.
The existing EngineCore client embedded in the serving process passes
`call_utility_async("pd_1c_transition", action, epoch, options)`.
Use the separately controlled local caller. The existing 1A/1B runner
does not wire this private caller. Keep GPU and service deployment pending
until this entry point, module imports and both-node admission are verified.

| Action | Options | Receipt and effect |
| --- | --- | --- |
| `fence` | `role` = `P` or `D` and `peer_engine_id` | `fenced` after native async drain and full scheduler pause. Start from an active eight-rank publication at `epoch - 1`. |
| `sleep` | Optional `timeout_s` for explicit Worker RPCs | `sleeping` after local cache reset, P LMCache drain, NIXL withdrawal and eight detach receipts, P LMCache unregister and native Sleep L2. |
| `restore` | Optional `timeout_s` for explicit Worker RPCs | `ready` after weights mapping, checkpoint reload, GPU KV mapping, eight original NIXL rank rebinds and P LMCache registration. Scheduler stays paused. |
| `publish` | None | `published` with eight payload digests and the NIXL compatibility hash. |
| `resume` | `peer_publication` from the opposite core | `resumed` after verifying matching roles, engine IDs, epoch, hashes and peer paused state. |

The two-side controller closes business ingress before either `fence`
and waits for both receipts at each barrier. Record the actual publications,
validate old/new ticket handling while ingress is gated, and open ingress
only after two resume receipts. An error keeps ingress closed. A rejected
transaction must go through the existing teardown and evidence capture;
its stage cannot advance. The controller owns the overall deadline and
the two nodes' independent release receipts. Helper timestamps are
per-host monotonic clock values.

The NIXL Worker reply ABI comes from native
`GPUWorker.get_kv_connector_handshake_metadata()` (`{tp_rank: payload}`),
cross-checked against `pd_nixl_worker_rebind("attach", epoch)` from
the request-epoch-patched `PDKimiNixlRebindWorkerExtension`.
Use that extension on D, and combine it with the patched
`KimiSleepWorkerExtension` in P's single worker extension class.
P records both connectors' rank/PID correspondence. Native
`GPUWorker.reload_weights(is_checkpoint_format=True)` returns `None`.
The Kimi checkpoint-reload overlay must be active on both sides.

Apply the core patch with zero fuzz and make the helper importable from
the overlay. CPU verification against the patched core and exact executor:

```bash
python3 -B test_pd_1c_engine_core.py \
  "$STAGED_VLLM/v1/engine/core.py" "$FROZEN_VLLM/v1/executor/abstract.py" -v
```

Six CPU tests use the frozen Core pause, native Future utility dispatch
and Executor sleep/wake method bodies with Worker fixtures. They cover
the P/D order, JSON receipt handoff, hidden queued work, checkpoint and
handshake failures, and absent or incompatible peer evidence. Original
worker identity on actual hardware, CuMem and NIXL registration, the
post-wake LMCache read and two-node NIXL transfer remain runtime gates.

