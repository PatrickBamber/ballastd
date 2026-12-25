"""The real GB10 (DGX Spark): left out unless asked for with ``pytest -m hardware``.

Only reads. Nothing here starts, stops or asks a model, so it may run next to them.
"""

from __future__ import annotations

import subprocess

import pytest

from ballastd.probes.libnvml import LibNvml
from ballastd.probes.linux_uma import LinuxUMAProbe

pytestmark = pytest.mark.hardware


def _smi(query: str) -> list[list[str]]:
    done = subprocess.run(  # noqa: S603
        ["nvidia-smi", query, "--format=csv,noheader,nounits"],  # noqa: S607
        capture_output=True,
        text=True,
        timeout=30,
        check=True,
    )
    return [[cell.strip() for cell in line.split(",")] for line in done.stdout.splitlines()]


def test_the_card_shares_its_memory_with_the_host() -> None:
    (card,) = LibNvml().cards()
    ((uuid, name),) = _smi("--query-gpu=uuid,name")
    assert (card.uuid, card.name) == (uuid, name)
    assert "GB10" in name
    assert card.memory is None


def test_the_memory_of_each_process_is_that_of_nvidia_smi() -> None:
    before = {int(pid): int(mib) for pid, mib in _smi("--query-compute-apps=pid,used_memory")}
    ours = {p.pid: p.used_bytes for p in LibNvml().processes()}
    after = {int(pid): int(mib) for pid, mib in _smi("--query-compute-apps=pid,used_memory")}
    steady = {pid: mib for pid, mib in before.items() if after.get(pid) == mib}
    if not steady:
        pytest.skip("no process uses the GPU")
    for pid, mib in steady.items():
        used = ours[pid]
        assert used is not None
        assert abs(used / 2**20 - mib) <= 1


def test_processes_of_the_gpu_fit_into_what_the_host_has_used() -> None:
    memory = LinuxUMAProbe().read_meminfo()
    figures = [p.used_bytes for p in LibNvml().processes()]
    assert None not in figures
    assert sum(used or 0 for used in figures) <= memory.mem_total - memory.mem_available
