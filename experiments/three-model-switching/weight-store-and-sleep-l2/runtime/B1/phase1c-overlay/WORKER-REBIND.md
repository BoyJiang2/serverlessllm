# PD 1C · Worker-side NIXL rebind

This candidate is scoped to Kimi TP8 on the frozen `sha256:7d6a368950d1685904baf87e86a2aa7f367c381901cf4a475936d03f2674ad6d` vLLM 0.20.1 runtime. It does not edit native NIXL source.

1. Close ingress on both nodes and drain the scheduler and transfer lifecycle. Withdraw the old scheduler metadata before calling the worker RPC.
2. Call `pd_nixl_worker_rebind('detach', next_epoch)` once per original worker. The helper requires empty send, receive, notification, ready and handshake state. It joins handshake callbacks before using the native shutdown method. Receipts include zero pending counts, KV view digest and old agent metadata digest.
3. Execute native Sleep L2, then wake weights, reload checkpoint, and wake GPU KV. Handle the P-side LMCache child separately. The NIXL helper preserves sibling connector objects and never calls their shutdown.
4. With workers still fenced, call `pd_nixl_worker_rebind('attach', next_epoch)`. The helper checks that the original views refer to mapped CuMem KV allocations before creating the new transport. Collect eight distinct agent metadata payloads on each node before publishing either side and allowing the next epoch. Use `NixlHandshakePayload(compatibility_hash=..., agent_metadata_bytes=bytes.fromhex(...))` for publication. Retain digests in evidence and keep raw payloads within the controller path.

Install the worker-only extension through `worker_extension_cls=pd_nixl_worker.PDKimiNixlRebindWorkerExtension`, or include it in the combined Kimi worker extension on P. The historical LMCache extension selects the active connector directly. P-side MultiConnector integration must select its LMCache child for those calls.

**Routing gate.** The frozen wire uses a two-element handshake request and frozen `ReqMeta.remote` lacks a generation field. The scheduler overlay after epoch 0 expects the remote rank and the epoch in a three-element request. Before reopening ingress, the remote epoch needs to travel with each new P ticket through D scheduling metadata so a stale block ticket cannot be reinterpreted against the current agent. A process-wide peer epoch alone cannot provide that check.

## CPU contract

Run `python3 -B /pd1c/test_pd_nixl_worker.py -v` inside the frozen image with `phase1c-overlay` mounted read-only at `/pd1c`, `--runtime=runc --network none` and no GPU. The test uses the exact native shutdown method body and mocked transport calls. Five tests pass. Runtime CuMem remapping, cross-node publication, actual RDMA read, and P-side Host KV restore remain to be measured.
