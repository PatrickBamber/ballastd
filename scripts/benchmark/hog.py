"""Another program that takes memory, as a build or a notebook does. For the ``trial`` suite.

It reads how many GiB it shall hold from its input, one number per line, and gets there at 1 GiB/s.
It never takes the last ``KEEP`` bytes of the machine: where a real program would go on and be
killed, it says ``short`` instead. It ends with its input.
"""

from __future__ import annotations

import mmap
import select
import sys
from pathlib import Path

CHUNK = 256 << 20
KEEP = 5 << 30


def available() -> int:
    for line in Path("/proc/meminfo").read_text().splitlines():
        if line.startswith("MemAvailable:"):
            return int(line.split()[1]) * 1024
    raise KeyError("MemAvailable")


def main() -> None:
    held: list[mmap.mmap] = []
    wanted, short = 0, False
    ones = b"\1" * CHUNK
    while True:
        if select.select([sys.stdin], [], [], 0.25)[0]:
            line = sys.stdin.readline()
            if not line:
                return
            wanted = max(0, round(float(line) * 4))
        while len(held) > wanted:
            held.pop().close()
        if len(held) == wanted:
            short = False
        elif available() - CHUNK < KEEP:
            if not short:
                print("short", flush=True)
            short = True
        else:
            memory = mmap.mmap(-1, CHUNK, flags=mmap.MAP_PRIVATE | mmap.MAP_ANONYMOUS)
            memory.write(ones)
            held.append(memory)
            short = False


if __name__ == "__main__":
    main()
