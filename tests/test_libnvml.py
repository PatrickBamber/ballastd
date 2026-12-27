"""The NVIDIA library, called directly: a stand-in answers instead of the driver."""

from __future__ import annotations

import subprocess
from typing import Any

import pytest

from ballastd.errors import ProbeError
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


class Smi:
    """``nvidia-smi``: not installed while ``answer`` is ``None``, else what it prints or raises."""

    def __init__(self, answer: str | Exception | None) -> None:
        self.answer = answer
        self.asked = 0

    def __call__(self, *_: Any, **__: Any) -> subprocess.CompletedProcess[str]:
        self.asked += 1
        if self.answer is None:
            raise FileNotFoundError("nvidia-smi")
        if isinstance(self.answer, Exception):
            raise self.answer
        return subprocess.CompletedProcess([], 0, self.answer)


ONE_CARD = "0, GPU-a, 100, 60, 30, 10, Card"


def test_a_missing_nvidia_smi_is_looked_for_again_only_after_a_while() -> None:
    now = 0.0
    smi = Smi(None)
    probe = NvmlProbe(smi, use_nvml=False, missing_for_s=30, clock=lambda: now)
    assert probe.read_gpu_process_memory() == ()
    assert probe.read_gpu_memory() == ()
    assert smi.asked == 1
    smi.answer = ONE_CARD
    now = 29.9
    assert probe.read_gpu_memory() == ()
    now = 30.0
    assert len(probe.read_gpu_memory()) == 1


def test_unless_told_otherwise_a_missing_nvidia_smi_is_looked_for_each_time() -> None:
    smi = Smi(None)
    probe = NvmlProbe(smi, use_nvml=False, clock=lambda: 0.0)
    assert probe.read_gpu_memory() == ()
    smi.answer = ONE_CARD
    assert len(probe.read_gpu_memory()) == 1


def test_an_nvidia_smi_that_ran_once_is_looked_for_each_time() -> None:
    smi = Smi(ONE_CARD)
    probe = NvmlProbe(smi, use_nvml=False, missing_for_s=30, clock=lambda: 0.0)
    assert len(probe.read_gpu_memory()) == 1
    smi.answer = None
    assert probe.read_gpu_memory() == ()
    smi.answer = ONE_CARD
    assert len(probe.read_gpu_memory()) == 1


@pytest.mark.parametrize("error", [PermissionError("denied"), subprocess.TimeoutExpired("x", 5)])
def test_no_other_failure_counts_as_not_installed(error: Exception) -> None:
    smi = Smi(error)
    probe = NvmlProbe(smi, use_nvml=False, missing_for_s=30, clock=lambda: 0.0)
    for _ in range(2):
        with pytest.raises(ProbeError):
            probe.read_gpu_memory()
    assert smi.asked == 2


def test_the_library_is_tried_also_while_nvidia_smi_counts_as_missing(library: Library) -> None:
    probe = NvmlProbe(Smi(None), missing_for_s=30, clock=lambda: 0.0)
    library.broken = True
    probe.library = LibNvml(lambda: library)
    assert probe.read_gpu_memory() == ()
    library.broken = False
    assert len(probe.read_gpu_memory()) == 1


class OldLibrary(Library):
    """A driver that has ``nvmlDeviceGetMemoryInfo`` but answers v2 with ``code``."""

    def __init__(self, code: int | None) -> None:
        super().__init__()
        self.code = code

    def __getattribute__(self, name: str) -> Any:
        if name == "nvmlDeviceGetMemoryInfo_v2":
            code = object.__getattribute__(self, "code")
            if code is None:
                raise AttributeError(name)
            return lambda *_: code
        return object.__getattribute__(self, name)

    def nvmlDeviceGetMemoryInfo(self, _: Any, memory: Any) -> int:
        if self.memory is None:
            return 3
        total, _reserved, free = self.memory
        memory._obj.total, memory._obj.free, memory._obj.used = total, free, total - free
        return 0


@pytest.mark.parametrize("code", [None, 13, 25])
def test_an_old_driver_is_asked_the_old_way(code: int | None) -> None:
    library = OldLibrary(code)
    (card,) = LibNvml(lambda: library).cards()
    assert card.memory == (100, 0, 30)
    library.memory = None
    assert LibNvml(lambda: library).cards()[0].memory is None


def test_another_error_of_v2_is_not_a_reason_for_v1() -> None:
    with pytest.raises(NvmlUnavailable):
        LibNvml(lambda: OldLibrary(15)).cards()


def test_windows_loads_the_library_from_system32_only(monkeypatch: pytest.MonkeyPatch) -> None:
    loaded: list[tuple[str, int]] = []

    def load(name: str, *, winmode: int | None = None) -> Library:
        loaded.append((name, winmode or 0))
        return Library()

    monkeypatch.setattr("sys.platform", "win32")
    monkeypatch.setattr("ctypes.CDLL", load)
    assert len(LibNvml().cards()) == 1
    assert loaded == [("nvml.dll", 0x800)]


def test_a_direct_reading_never_starts_nvidia_smi(library: Library) -> None:
    def smi(*_: Any, **__: Any) -> subprocess.CompletedProcess[str]:
        raise AssertionError("nvidia-smi was started")

    probe = NvmlProbe(smi)
    probe.library = LibNvml(lambda: library)
    found = probe.read_direct()
    assert found is not None
    assert [c.vram_reserved for c in found] == [10]
    library.broken = True
    assert probe.read_direct() is None
    assert NvmlProbe(smi, use_nvml=False).read_direct() is None
