#!/usr/bin/env python3
"""Standalone NIXL UCX READ from P to D, using one small buffer per rank."""

import argparse
import base64
from contextlib import ExitStack
import hashlib
import json
import os
import re
import socket
import time


P_ADDRESS = "@@P_ADDRESS@@"
D_ADDRESS = "@@D_ADDRESS@@"
BACKENDS = ["UCX"]


def require(condition, message):
    if not condition:
        raise ValueError(message)


def check_timeout(deadline):
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError("NIXL smoke deadline reached")
    return remaining


def send(stream, value):
    stream.write(json.dumps(value).encode() + b"\n")
    stream.flush()


def receive(stream):
    data = stream.readline(4 << 20)
    require(data.endswith(b"\n"), "incomplete or oversized control message")
    value = json.loads(data)
    require(isinstance(value, dict), "invalid control message")
    return value


def fixture(size, rank):
    pattern = bytes((index * 13 + rank * 17) % 251 for index in range(251))
    return (pattern * ((size + len(pattern) - 1) // len(pattern)))[:size]


def sha(data):
    return hashlib.sha256(data).hexdigest()


def output(role, args, state, **fields):
    print(json.dumps(dict(role=role, run_id=args.run_id, rank=args.rank, port=args.port,
                          memory=args.memory, ucx_net_devices=os.environ["UCX_NET_DEVICES"],
                          ucx_tls=os.environ["UCX_TLS"],
                          ucx_rndv_rails=int(os.environ["UCX_MAX_RNDV_RAILS"]),
                          threads=args.threads, state=state, **fields)), flush=True)


def serve(args, agent, tensor, expected, deadline):
    # 管理网控制通道只交换描述符和结果，KV 字节由 UCX 直接读取。
    with socket.socket() as listener:
        listener.settimeout(check_timeout(deadline))
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        listener.bind((args.prefill, args.port))
        listener.listen(1)
        output("P", args, "listening")
        conn, remote = listener.accept()
        with conn, conn.makefile("rwb") as stream:
            require(remote[0] == args.decode, f"unexpected control peer {remote[0]}")
            conn.settimeout(check_timeout(deadline))
            metadata = agent.get_agent_metadata()
            send(stream, dict(run_id=args.run_id, rank=args.rank, memory=args.memory, bytes=args.size,
                              address=tensor.data_ptr(), device=args.device_index,
                              metadata=base64.b64encode(metadata).decode()))
            ack = receive(stream)
            require(ack == {"state": "DONE", "sha256": expected, "bytes": args.size},
                    f"invalid D READ acknowledgment: {ack}")
            notification = f"{args.run_id}:{args.rank}".encode()
            while True:
                messages = agent.get_new_notifs(BACKENDS)
                if notification in messages.get(args.decode_name, ()) or notification in messages.get(
                    args.decode_name.encode(), ()
                ):
                    break
                check_timeout(deadline)
                time.sleep(0.01)
            send(stream, {"acknowledged": True})
            output("P", args, "passed", bytes=args.size, expected_sha256=expected,
                   d_ack_sha256=ack["sha256"], nixl_notification=True)


def read(args, agent, tensor, expected, deadline, cleanup):
    while True:
        try:
            conn = socket.create_connection((args.prefill, args.port),
                                            timeout=min(1, check_timeout(deadline)),
                                            source_address=(args.decode, 0))
            break
        except (ConnectionRefusedError, TimeoutError):
            check_timeout(deadline)
            time.sleep(0.05)
    with conn, conn.makefile("rwb") as stream:
        conn.settimeout(check_timeout(deadline))
        peer = receive(stream)
        require((peer["run_id"], peer["rank"], peer["memory"], peer["bytes"])
                == (args.run_id, args.rank, args.memory, args.size) and peer["address"] > 0
                and 0 <= peer["device"] < 8, "P metadata does not match this probe")
        name = agent.add_remote_agent(base64.b64decode(peer["metadata"], validate=True))
        require(name in {args.prefill_name, args.prefill_name.encode()}, f"wrong NIXL agent {name}")
        cleanup.callback(agent.remove_remote_agent, name)
        local = agent.prep_xfer_dlist("", [(tensor.data_ptr(), args.size, args.device_index)],
                                     args.memory, BACKENDS)
        cleanup.callback(agent.release_dlist_handle, local)
        remote = agent.prep_xfer_dlist(name, [(peer["address"], args.size, peer["device"])],
                                      args.memory, BACKENDS)
        cleanup.callback(agent.release_dlist_handle, remote)
        handle = agent.make_prepped_xfer("READ", local, [0], remote, [0],
                                        notif_msg=f"{args.run_id}:{args.rank}".encode(),
                                        backends=BACKENDS)
        cleanup.callback(agent.release_xfer_handle, handle)
        status = agent.transfer(handle)
        while status == "PROC":
            check_timeout(deadline)
            time.sleep(0.01)
            status = agent.check_xfer_state(handle)
        require(status == "DONE", f"NIXL READ finished in state {status}")
        telemetry = agent.get_xfer_telemetry(handle)
        require(telemetry.totalBytes == args.size and telemetry.descCount == 1,
                "NIXL telemetry does not match the requested transfer")
        received = sha(tensor.cpu().numpy().tobytes())
        require(received == expected, f"checksum mismatch: received {received}, expected {expected}")
        send(stream, {"state": status, "sha256": received, "bytes": telemetry.totalBytes})
        require(receive(stream) == {"acknowledged": True}, "P did not confirm delivery notification")
        output("D", args, "passed", bytes=telemetry.totalBytes, descriptors=telemetry.descCount,
               backend=agent.query_xfer_backend(handle), expected_sha256=expected,
               actual_sha256=received, native_state=status)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("role", choices=("P", "D"))
    parser.add_argument("--run-id", required=True)
    parser.add_argument("--rank", type=int, choices=range(8), default=0)
    parser.add_argument("--gpu", type=int, choices=range(8))
    parser.add_argument("--base-port", type=int, default=25731)
    parser.add_argument("--bytes", type=int, default=65536, dest="size")
    parser.add_argument("--rails", default="1,2,3,4")
    parser.add_argument("--threads", type=int, choices=range(1, 9), default=4)
    parser.add_argument("--timeout", type=int, default=45)
    parser.add_argument("--dram", action="store_true", help="use a CPU buffer with the same cross-node RDMA path")
    args = parser.parse_args()
    require(re.fullmatch(r"[A-Za-z0-9-]{1,30}", args.run_id), "invalid smoke run ID")
    args.port = args.base_port + args.rank
    require(25000 <= args.port < 26000 and 256 <= args.size <= 16 << 20 and 5 <= args.timeout <= 120,
            "port or buffer size is outside the smoke bounds")
    rails = args.rails.split(",")
    require(set(rails) <= set("1234") and len(set(rails)) == len(rails),
            "expected a unique comma-separated subset of rails 1,2,3,4")
    args.prefill, args.decode = P_ADDRESS, D_ADDRESS
    require(socket.gethostname().split(".")[0] in
            ({"@@P_HOST@@", "@@P_HOST@@"} if args.role == "P" else {"@@D_HOST@@", "@@D_HOST@@"}),
            "role does not match the assigned host")
    args.prefill_name = f"{args.run_id}-P{args.rank}"
    args.decode_name = f"{args.run_id}-D{args.rank}"
    args.memory = "DRAM" if args.dram else "VRAM"
    args.device_index = 0 if args.dram else (args.rank if args.gpu is None else args.gpu)
    os.environ["UCX_TLS"] = "rc,self" if args.dram else "rc,self,cuda_copy,cuda_ipc"
    os.environ["UCX_NET_DEVICES"] = ",".join(f"mlx5_{rail}:1" for rail in rails)
    os.environ["UCX_MAX_RNDV_RAILS"] = str(len(rails))
    os.environ["UCX_IB_GID_INDEX"] = "3"
    os.environ["UCX_RCACHE_MAX_UNRELEASED"] = "1024"

    from nixl._api import nixl_agent, nixl_agent_config
    import torch

    deadline = time.monotonic() + args.timeout
    data = fixture(args.size, args.rank)
    expected = sha(data)
    device = "cpu" if args.dram else f"cuda:{args.device_index}"
    if not args.dram:
        torch.cuda.set_device(args.device_index)
    if args.role == "P":
        tensor = torch.frombuffer(bytearray(data), dtype=torch.uint8).to(device)
    else:
        tensor = torch.full((args.size,), 255, dtype=torch.uint8, device=device)
    if not args.dram:
        torch.cuda.synchronize(args.device_index)
    name = args.prefill_name if args.role == "P" else args.decode_name
    agent = nixl_agent(name, nixl_agent_config(num_threads=args.threads, capture_telemetry=True))
    with ExitStack() as cleanup:
        registration = agent.register_memory([(tensor.data_ptr(), args.size, args.device_index, "")],
                                             args.memory, BACKENDS)
        cleanup.callback(agent.deregister_memory, registration, BACKENDS)
        output(args.role, args, "registered", bytes=args.size, gpu=args.device_index)
        if args.role == "P":
            serve(args, agent, tensor, expected, deadline)
        else:
            read(args, agent, tensor, expected, deadline, cleanup)


if __name__ == "__main__":
    main()
