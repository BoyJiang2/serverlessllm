# PD 1C · NIXL request epoch

`request-epoch.patch` applies only to the isolated Kimi 1C tree. Its bases are the frozen image's `nixl/metadata.py` and `nixl/worker.py`, `nixl/scheduler.py` after `scheduler-publication.patch`, and the worker overlay `pd_nixl_worker.py`.

```bash
cd "$CANDIDATE"
# With pristine NIXL sources under nixl/, apply the publication patch first.
patch --batch --fuzz=0 nixl/scheduler.py < "$OVERLAY/scheduler-publication.patch"
patch --batch --fuzz=0 -p1 < "$OVERLAY/request-epoch.patch"
```

- P stamps the active positive publication epoch on each completed producer ticket. Epoch zero keeps the legacy ticket keys and two-element handshake.
- D checks the epoch before matching, reading allocated block IDs or scheduling an abort notification. The epoch stays with the ticket and is copied into `ReqMeta.remote`. Positive epochs use the producer listener's three-element handshake. An empty reply cannot register an agent.
- Worker futures and agent caches use `(engine_id, epoch)`. The unchanged low-level descriptor tables are scoped to the worker instance. `bind_request_epoch` accepts a positive epoch only on a fresh worker, and each request is checked before block lookup or transfer. Stale work queued for later execution is checked again in `_read_blocks_for_req`.
- This is a coordinated 1P+1D pair. Both sides publish the same epoch before routing resumes. The patch binds the replacement worker before its first registration. Keep the route and local scheduler fenced from the first withdrawal until both nodes have published all eight new payloads.

The current router carries the producer's full `kv_transfer_params` to D and already rejects user-supplied transfer metadata. Its owner still needs to verify the route gate and acknowledged epoch on both sides. For an explicit routed error on a stale ticket, validate the expected epoch before dispatching to EngineCore. The scheduler checks are a fail-closed backstop and may fail the trial when directly exercised.

## CPU verification

`python3 -B /overlay/test_request_epoch.py /candidate -v` runs inside the frozen vLLM 0.20.1 image with the overlay and staging directories mounted read-only, without a GPU. The six tests use the actual patched control functions and native msgpack to cover both wire formats, stale/malformed tickets, withdrawal, already populated cache, and handshake future/agent keys. The existing scheduler publication test also passes against the composed candidate with actual loopback TCP across three epochs (24 payloads). A separate CPU test of the existing router preserved the producer's epoch and block IDs.

Raw agent payloads remain on the private controller path. Keep their SHA-256 digests in experiment receipts. Actual CuMem remap, UCX/NIXL registrations, transfer and P Host KV retrieval remain runtime acceptance gates.
