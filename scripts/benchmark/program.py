"""The program that the isolated daemon starts: allocates an exact amount, then waits.

It writes when it started, was ready and was told to end, on the clock of the whole system.
"""

from __future__ import annotations

import argparse
import ctypes
import json
import mmap
import os
import signal
import socket
import time
from collections.abc import Callable
from pathlib import Path

MIB = 1 << 20
PAGE = 4096


def cuda(size: int) -> tuple[object, Callable[[int, float], None]]:
    """Open a CUDA context and fill ``size`` bytes of device memory.

    The second value holds more of it for a moment.
    """
    lib = ctypes.CDLL("libcuda.so.1")

    def call(name: str, *args: object) -> None:
        if code := getattr(lib, name)(*args):
            raise RuntimeError(f"{name} failed with {code}")

    device, context, pointer = ctypes.c_int(), ctypes.c_void_p(), ctypes.c_uint64()
    call("cuInit", 0)
    call("cuDeviceGet", ctypes.byref(device), 0)
    call("cuCtxCreate_v2", ctypes.byref(context), 0, device)
    if size:
        call("cuMemAlloc_v2", ctypes.byref(pointer), ctypes.c_size_t(size))
        call("cuMemsetD8_v2", pointer, ctypes.c_ubyte(1), ctypes.c_size_t(size))

    def spike(extra: int, seconds: float) -> None:
        more = ctypes.c_uint64()
        call("cuMemAlloc_v2", ctypes.byref(more), ctypes.c_size_t(extra))
        time.sleep(seconds)
        call("cuMemFree_v2", more)

    return (lib, context, pointer), spike


def host_spike(extra: int, seconds: float) -> None:
    memory = private(extra)
    time.sleep(seconds)
    memory.close()


def touch(memory: mmap.mmap) -> None:
    """Go round the pages slowly (about 40 MiB/s), until told to end."""
    offset = 0
    while signal.sigtimedwait({signal.SIGTERM, signal.SIGINT}, 0.01) is None:
        for _ in range(100):
            memory[offset] = 1
            offset = (offset + PAGE) % len(memory)


def private(size: int) -> mmap.mmap:
    memory = mmap.mmap(-1, size, flags=mmap.MAP_PRIVATE | mmap.MAP_ANONYMOUS)
    for offset in range(0, size, PAGE):
        memory[offset] = 1
    return memory


def shared(size: int) -> mmap.mmap:
    descriptor = os.memfd_create("benchmark")
    os.ftruncate(descriptor, size)
    memory = mmap.mmap(descriptor, size)
    for offset in range(0, size, PAGE):
        memory[offset] = 1
    return memory


def reread(path: Path) -> None:
    """Read a file twice, so that its pages count as active."""
    for _ in range(2):
        with path.open("rb", buffering=0) as file:
            while file.read(MIB):
                pass


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--name", required=True)
    parser.add_argument("--events", type=Path, required=True)
    parser.add_argument("--port", type=int, required=True)
    parser.add_argument("--private-mib", type=int, default=0)
    parser.add_argument("--shared-mib", type=int, default=0)
    parser.add_argument("--file", type=Path)
    parser.add_argument("--cuda-mib", type=int)
    parser.add_argument("--delay-ms", type=int, default=0)
    parser.add_argument("--spike-mib", type=int, default=0)
    parser.add_argument("--spike-ms", type=int, default=0)
    parser.add_argument("--spike-on-gpu", type=int, default=0)
    parser.add_argument("--touch", type=int, default=0)
    args, _ = parser.parse_known_args()

    def note(event: str) -> None:
        row = {"name": args.name, "pid": os.getpid(), "event": event, "at": time.monotonic()}
        with args.events.open("a") as file:
            file.write(json.dumps(row) + "\n")

    note("start")
    ends = {signal.SIGTERM, signal.SIGINT}
    signal.pthread_sigmask(signal.SIG_BLOCK, {*ends, signal.SIGUSR1})
    time.sleep(args.delay_ms / 1000)
    held: list[object] = []
    spike: Callable[[int, float], None] = host_spike
    memory = private(args.private_mib * MIB) if args.private_mib else None
    if args.shared_mib:
        held.append(shared(args.shared_mib * MIB))
    if args.file:
        reread(args.file)
    if args.cuda_mib is not None:
        kept, on_gpu = cuda(args.cuda_mib * MIB)
        held.append(kept)
        spike = on_gpu if args.spike_on_gpu else host_spike
    with socket.create_server(("127.0.0.1", args.port), backlog=64):
        note("ready")
        while signal.sigwait({*ends, signal.SIGUSR1}) == signal.SIGUSR1:
            if args.touch and memory:
                touch(memory)
                break
            note("spike-start")
            spike(args.spike_mib * MIB, args.spike_ms / 1000)
            note("spike-end")
    note("end")


if __name__ == "__main__":
    main()
