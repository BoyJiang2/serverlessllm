"""Non-streaming 1P + 1D router for the vLLM NIXL pull protocol."""

import argparse
from contextlib import contextmanager
import fcntl
import json
import os
from pathlib import Path
import re
import time
import urllib.request
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.error import HTTPError, URLError


ENDPOINTS = {"/v1/completions", "/v1/chat/completions"}
DIRECT = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def closed_marker(lock_path):
    return lock_path.with_name(lock_path.name + '.closed')


def read_model_route(raw):
    model, epoch = raw.decode('ascii').split()
    epoch = int(epoch)
    if model not in ('-', 'K', 'G', 'D') or epoch < 0 or (model == '-' and epoch != 0):
        raise ValueError('invalid active model route')
    return model, epoch


@contextmanager
def request_admission(lock_path, model_routes=None):
    if lock_path is None:
        yield True, None
        return
    try:
        stream = lock_path.open('rb')
    except OSError:
        yield False, None
        return
    with stream:
        try:
            fcntl.flock(stream, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except OSError:
            yield False, None
            return
        try:
            raw = stream.read(64)
            if model_routes is not None:
                state = read_model_route(raw)
                yield_allowed = state[0] in model_routes
            else:
                state = int(raw)
                yield_allowed = state >= 0
        except (OSError, ValueError):
            yield False, None
            return
        yield yield_allowed and not closed_marker(lock_path).exists(), state


@contextmanager
def fence_router(lock_path, deadline_ns):
    # 标记先关闭新请求，共享锁继续保护旧请求直到它们拿到完整响应。
    marker = closed_marker(lock_path)
    marker.touch(exist_ok=False)
    with lock_path.open('r+b') as stream:
        while True:
            if time.monotonic_ns() >= deadline_ns:
                raise TimeoutError('router admission drain deadline reached')
            try:
                fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                time.sleep(0.02)
        yield stream
        # 事务异常或超时会保留关闭标记，等待控制器清理。
        marker.unlink()


def commit_router_epoch(stream, epoch):
    if type(epoch) is not int or epoch < 1:
        raise ValueError('invalid router epoch')
    stream.seek(0)
    if int(stream.read(64)) != epoch - 1:
        raise ValueError('router epoch does not advance by one')
    stream.seek(0)
    stream.write(f'{epoch}\n'.encode())
    stream.truncate()
    stream.flush()
    os.fsync(stream.fileno())


def forward(base, endpoint, body, request_id, timeout):
    headers = {"Content-Type": "application/json", "X-Request-Id": request_id}
    if token := os.environ.get("VLLM_API_KEY"):
        headers["Authorization"] = f"Bearer {token}"
    request = urllib.request.Request(base + endpoint, data=json.dumps(body).encode(), headers=headers)
    with DIRECT.open(request, timeout=timeout) as response:
        return json.load(response)


def route(forwarder, prefill, decode, endpoint, request, request_id, timeout,
          expected_epoch=None, expected_engine_id=None):
    # P 只生成一个 token，用它返回的传输元数据调用 D。
    prefill_request = dict(request)
    prefill_request.update(stream=False, max_tokens=1, kv_transfer_params={
        "do_remote_decode": True, "do_remote_prefill": False,
        "remote_engine_id": None, "remote_block_ids": None,
        "remote_host": None, "remote_port": None,
    })
    if "max_completion_tokens" in prefill_request:
        prefill_request["max_completion_tokens"] = 1
    for key in ("stream_options", "min_tokens", "min_completion_tokens"):
        prefill_request.pop(key, None)
    upstream = forwarder(prefill, endpoint, prefill_request, request_id, timeout)
    params = upstream.get("kv_transfer_params") if isinstance(upstream, dict) else None
    if (not isinstance(params, dict) or params.get("do_remote_prefill") is not True
            or not params.get("remote_engine_id") or not params.get("remote_block_ids")):
        raise ValueError("Prefill did not return a remote KV transfer receipt")
    remote_epoch = params.get("remote_epoch", 0)
    if expected_epoch is not None and (type(remote_epoch) is not int or remote_epoch != expected_epoch):
        raise ValueError("Prefill returned a stale or invalid KV transfer epoch")
    if expected_engine_id is not None and params["remote_engine_id"] != expected_engine_id:
        raise ValueError("Prefill transferred KV from a different model engine")
    print(json.dumps({"event": "prefill_transfer_ready", "request_id": request_id,
                      "prefill_response_id": upstream.get("id"),
                      "remote_block_ids": params["remote_block_ids"], "remote_request_id": params.get("remote_request_id"),
                      "remote_engine_id": params["remote_engine_id"], "remote_epoch": remote_epoch, "wall_ns": time.time_ns(),
                      "monotonic_ns": time.monotonic_ns()}), flush=True)
    result = forwarder(decode, endpoint, dict(request, kv_transfer_params=params), request_id, timeout)
    print(json.dumps({"event": "decode_response", "request_id": request_id,
                      "decode_response_id": result.get("id"), "wall_ns": time.time_ns(),
                      "monotonic_ns": time.monotonic_ns()}), flush=True)
    return result


class Handler(BaseHTTPRequestHandler):
    def reply(self, status, data, request_id=None):
        body = json.dumps(data, ensure_ascii=False).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        if request_id is not None:
            self.send_header("X-Request-Id", request_id)
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path == "/healthcheck":
            self.reply(200, {"status": "ok"})
        else:
            self.reply(404, {"error": "unknown endpoint"})

    def do_POST(self):
        if self.path not in ENDPOINTS:
            self.reply(404, {"error": "unknown endpoint"})
            return
        request_id = self.headers.get("X-Request-Id") or uuid.uuid4().hex
        if re.fullmatch(r"[A-Za-z0-9_.-]{1,96}", request_id) is None:
            self.reply(400, {"error": "invalid request ID"})
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if not 0 < length <= 4 * 1024 * 1024:
                raise ValueError("invalid request size")
            request = json.loads(self.rfile.read(length))
            if not isinstance(request, dict) or request.get("stream", False):
                raise ValueError("expected a non-streaming request")
            if "kv_transfer_params" in request:
                raise ValueError("the router supplies KV transfer metadata")
        except (ValueError, UnicodeError) as exc:
            self.reply(400, {"error": str(exc)}, request_id)
            return
        cfg = self.server.config
        with request_admission(cfg.admission_lock, getattr(cfg, 'model_routes', None)) as (admitted, epoch):
            if not admitted:
                self.reply(503, {"error": "model transition in progress"}, request_id)
                return
            self.dispatch(request, request_id, epoch)

    def dispatch(self, request, request_id, epoch):
        cfg = self.server.config
        model_routes = getattr(cfg, 'model_routes', None)
        engine_id = None
        if model_routes is None:
            prefill, decode = cfg.prefill, cfg.decode
        else:
            model, epoch = epoch
            current = model_routes[model]
            if request.get('model') != current['served_model_name']:
                self.reply(409, {'error': 'requested model is not active'}, request_id)
                return
            prefill, decode, engine_id = current['prefill'], current['decode'], current['prefill_engine_id']
        print(json.dumps({"event": "router_request", "request_id": request_id, "endpoint": self.path,
                          "wall_ns": time.time_ns(), "monotonic_ns": time.monotonic_ns()}), flush=True)
        try:
            response = route(forward, prefill, decode, self.path, request, request_id, cfg.timeout,
                             expected_epoch=epoch, expected_engine_id=engine_id)
        except HTTPError as exc:
            upstream = exc.read().decode(errors="replace")
            print(json.dumps({"event": "upstream_http_error", "request_id": request_id,
                              "status": exc.code, "body": upstream, "url": exc.url}), flush=True)
            self.reply(502, {"error": str(exc), "upstream_status": exc.code,
                             "upstream_body": upstream}, request_id)
            return
        except (URLError, ValueError, TimeoutError) as exc:
            self.reply(502, {"error": str(exc)}, request_id)
            return
        self.reply(200, response, request_id)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--prefill")
    parser.add_argument("--decode")
    parser.add_argument("--route-table", type=Path)
    parser.add_argument("--port", type=int, required=True)
    parser.add_argument("--timeout", type=int, default=240)
    parser.add_argument("--admission-lock", type=Path)
    args = parser.parse_args()
    if args.route_table is not None:
        if args.prefill or args.decode or args.admission_lock is None:
            parser.error('--route-table requires --admission-lock and no fixed P/D URLs')
        args.model_routes = json.loads(args.route_table.read_text())
        keys = {'prefill', 'decode', 'served_model_name', 'prefill_engine_id'}
        if (not args.model_routes or set(args.model_routes) - {'K', 'G', 'D'}
                or any(set(entry) != keys or any(not isinstance(v, str) or not v for v in entry.values())
                       for entry in args.model_routes.values())):
            parser.error('invalid route table')
    elif not args.prefill or not args.decode:
        parser.error('--prefill and --decode are required without --route-table')
    # 让成批到达的探针进入待接入队列，避免默认 backlog 5 造成连接级丢弃。
    class RouterServer(ThreadingHTTPServer):
        request_queue_size = 512

    with RouterServer(("127.0.0.1", args.port), Handler) as server:
        server.config = args
        server.serve_forever()


if __name__ == "__main__":
    main()
