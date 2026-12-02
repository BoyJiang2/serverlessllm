# PD 1C NIXL scheduler publication

This TP8 candidate applies to the Kimi vLLM 0.20.1 image
`sha256:7d6a368950d1685904baf87e86a2aa7f367c381901cf4a475936d03f2674ad6d`.
The exact base scheduler at
`/opt/sllm-v4/lib/python3.12/site-packages/vllm/distributed/kv_transfer/kv_connector/v1/nixl/scheduler.py`
has SHA-256 `dae4308c3545aeedcedbff6a6dfb15b9d7429b0995b88e4a5fc9c7bcca65b319`.
The patched file has SHA-256
`494f347327ba17fb1f50a14bdbcd4b5137e17004cafd5cb80626d1de0fd4e94d`.

## 1C control points

1. Initial EngineCore startup publishes its collected worker payloads via the
   existing `set_xfer_handshake_metadata(metadata)`. This starts one listener
   at epoch 0. The original `(GET_META_MSG, rank)` request works at epoch 0.
2. Close ingress and drain the P and D request and transfer lifecycles. On
   each EngineCore, select `NixlConnector.connector_scheduler` directly or
   through the NIXL child of `MultiConnector`. Call
   `withdraw_xfer_handshake_metadata(epoch=old_epoch)` and record the returned
   next epoch on each side before worker deregistration and GPU KV unmapping.
3. Once all eight original workers on a side have remapped and registered
   their new NIXL agents, gather the rank payloads with
   `get_kv_connector_handshake_metadata()`. Call
   `publish_xfer_handshake_metadata(metadata, epoch=next_epoch)`. Keep ingress
   gated until both sides have published. Each publication requires exactly
   eight distinct payloads and rejects any previously published payload.
4. Future Worker integration must send
   `(GET_META_MSG, remote_rank, remote_epoch)` from its handshake path.
   Bind the expected epoch to that request's remote engine ticket before
   dispatch. Evict peer agent and descriptor caches during Worker rebind so
   subsequent transfers perform this handshake. A legacy request, stale
   epoch, invalid rank, or request during withdrawal receives an empty reply.
   The caller must treat it as failed admission and fail closed.

The epoch gates requests that reach the listener. An old payload already
returned to a caller remains usable by that caller until its worker-side
transfer state is drained and retired. Keep unique request identities and
controller ingress fencing across the transition.

## CPU contract

Verify the base scheduler SHA-256, then apply the patch with
`patch --batch --fuzz=0 -o patched-scheduler.py scheduler.py < scheduler-publication.patch`.
With the pinned image's CPU Python, run
`python3 -B test_scheduler_publication.py patched-scheduler.py metadata.py`.
The test executes the patched scheduler's own listener methods with real
ZeroMQ TCP and msgspec in a network-isolated CPU container. It verifies
24 exact rank payloads across three epochs, withdrawal, stale and malformed
requests, stale/partial/duplicate publications, and shutdown. Two-host receiver
integration and CuMem/RDMA rebind remain 1C runtime gates.
