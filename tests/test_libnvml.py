"""The NVIDIA library, called directly: a stand-in answers instead of the driver."""

from __future__ import annotations

import subprocess
from typing import Any

import pytest

from ballastd.probes.libnvml import LibNvml, NvmlUnavailable
from ballastd.probes.nvml import NvmlProbe

UNKNOWN = 2**64 - 1


class Library:
    """One card. ``memory`` is ``None`` on a unified-memory GPU, ``broken`` fails each call."""

    def __init__(self) -> None:
        self.memory: tuple[int, int, int] | None = (100, 10, 30)
        self.rows: list[tuple[int, int]] = [(5, 60)]
        self.load: int | None = 0
        self.broken = False
        self.started = self.ended = 0

    def nvmlInit_v2(self) -> int:
        self.started += 1
        return 9 if self.broken else 0

    def nvmlShutdown(self) -> int:
        self.ended += 1
        return 0

    def nvmlDeviceGetCount_v2(self, count: Any) -> int:
        count._obj.value = 1
        return 15 if self.broken else 0

    def nvmlDeviceGetHandleByIndex_v2(self, index: Any, handle: Any) -> int:
        handle._obj.value = 1 + index.value
        return 0

    def nvmlDeviceGetUUID(self, _: Any, text: Any, size: Any) -> int:
        text.value = b"GPU-a"[: size.value]
        return 0

    def nvmlDeviceGetName(self, _: Any, text: Any, size: Any) -> int:
        return 3

    def nvmlDeviceGetMemoryInfo_v2(self, _: Any, memory: Any) -> int:
        if self.memory is None:
            return 3
        memory._obj.total, memory._obj.reserved, memory._obj.free = self.memory
        return 0

    def nvmlDeviceGetComputeRunningProcesses_v3(self, _: Any, count: Any, rows: Any) -> int:
        room, count._obj.value = count._obj.value, len(self.rows)
        if room < len(self.rows):
            return 7
        for row, (pid, used) in zip(rows, self.rows, strict=False):
            row.pid, row.used = pid, used
        return 0

    def nvmlDeviceGetUtilizationRates(self, _: Any, used: Any) -> int:
        if self.load is None:
            return 3
        used._obj.gpu = self.load
        return 0


@pytest.fixture
def library() -> Library:
    return Library()


@pytest.fixture
def probe(library: Library) -> NvmlProbe:
    def smi(*_: Any, **__: Any) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess([], 0, "")

    found = NvmlProbe(smi)
    found.library = LibNvml(lambda: library)
    return found


def test_it_is_loaded_once_and_kept(probe: NvmlProbe, library: Library) -> None:
    before = probe.direct
    (card,) = probe.read_gpu_memory()
    assert (card.uuid, card.name, card.vram_used, card.vram_reserved) == ("GPU-a", None, 60, 10)
    assert [(p.pid, p.used_bytes) for p in probe.read_gpu_process_memory()] == [(5, 60)]
    assert (before, probe.direct) == (False, True)
    assert (library.started, library.ended) == (1, 0)


def test_unified_memory_and_an_unknown_figure(probe: NvmlProbe, library: Library) -> None:
    library.memory, library.rows = None, [(5, UNKNOWN), (6, 0)]
    assert probe.read_gpu_memory()[0].shared_memory
    assert [p.used_bytes for p in probe.read_gpu_process_memory()] == [None, 0]


def test_more_processes_than_fit_at_first(probe: NvmlProbe, library: Library) -> None:
    library.rows = [(pid, pid) for pid in range(1, 301)]
    assert len(probe.read_gpu_process_memory()) == 300


def test_whether_it_works(probe: NvmlProbe, library: Library) -> None:
    assert probe.busy() is False
    library.load = 7
    assert probe.busy() is True
    library.load = None
    assert probe.busy() is None


def test_an_error_falls_back_and_the_library_is_loaded_again(
    probe: NvmlProbe, library: Library
) -> None:
    probe.read_gpu_memory()
    library.broken = True
    assert probe.read_gpu_memory() == ()
    failed = probe.direct
    assert library.ended == 1
    assert probe.busy() is None
    library.broken = False
    assert len(probe.read_gpu_memory()) == 1
    assert (failed, probe.direct) == (False, True)


def test_no_library(probe: NvmlProbe) -> None:
    def missing() -> None:
        raise OSError("no such library")

    probe.library = LibNvml(missing)
    assert probe.read_gpu_memory() == ()
    with pytest.raises(NvmlUnavailable):
        LibNvml(missing).cards()
