"""Query the previous model's token prefix under the currently active model."""

import hashlib
import json
import sys
import uuid


def lookup(port, namespace, tokens):
    from lmcache.v1.multiprocess.custom_types import IPCCacheServerKey
    from lmcache.v1.multiprocess.transport.zmq_impl import create_request_client

    assert len(tokens) == 512 and all(type(token) is int and token >= 0 for token in tokens)
    request_id = 'v11-b2-namespace-' + uuid.uuid4().hex
    key = IPCCacheServerKey(model_name=namespace, world_size=1, worker_id=None, token_ids=tuple(tokens),
                            start=0, end=len(tokens), request_id=request_id, num_kv_readers=1)
    client = create_request_client(f'tcp://127.0.0.1:{port}')
    try:
        assert client.lookup(key, 8).result(timeout=15) is None
        try:
            chunks = client.wait_prefetch_status(request_id, 15).result(timeout=18)
            if chunks is None:
                raise TimeoutError(request_id)
            return dict(namespace=namespace, request_id=request_id, hit_tokens=chunks * 256,
                        token_sha256=hashlib.sha256(json.dumps(tokens, separators=(',', ':')).encode()).hexdigest())
        finally:
            assert client.free_lookup_locks(key, 8).result(timeout=15) is None
            assert client.end_session(request_id).result(timeout=15) is None
    finally:
        client.close()


if __name__ == '__main__':
    request = json.load(sys.stdin)
    print(json.dumps(lookup(request['port'], request['namespace'], request['tokens'])))
