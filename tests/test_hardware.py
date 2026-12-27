"""Real NVIDIA hardware: left out unless asked for with ``pytest -m hardware``.

Only reads. Nothing here starts, stops or asks a model, so it may run next to them. What holds
only for the GB10 (DGX Spark) or only on Linux is skipped elsewhere. The tests without the
marker prove that with made-up cards, and run everywhere.
"""

from __future__ import annotations

import subprocess
import sys
from dataclasses import replace

import pytest

from ballastd.probes.libnvml import Card, CardProcess, LibNvml
from ballastd.probes.linux_uma import LinuxUMAProbe
from ballastd.probes.protocol import MemInfo


def _smi(query: str) -> list[list[str]]:
    done = subprocess.run(  # noqa: S603
        ["nvidia-smi", query, "--format=csv,noheader,nounits"],  # noqa: S607
        capture_output=True,
        text=True,
        timeout=30,
        check=True,
    )
    return [[cell.strip() for cell in line.split(",")] for line in done.stdout.splitlines()]


def _is_gb10(cards: tuple[Card, ...]) -> bool:
    return any("GB10" in (card.name or "") for card in cards)


def _the_gb10() -> Card:
    """The only card of a DGX Spark; skips the test on any other machine."""
    cards = LibNvml().cards()
    if not _is_gb10(cards):
        pytest.skip(f"only for a GB10, not for {[card.name for card in cards]}")
    (card,) = cards
    return card


def _smi_processes(*, all_known: bool) -> dict[tuple[str, int], int]:
    """MiB per card and process, without those that ``nvidia-smi`` has no number for."""
    rows = _smi("--query-compute-apps=gpu_uuid,pid,used_memory")
    known = {(uuid, int(pid)): int(mib) for uuid, pid, mib in rows if mib.isdecimal()}
    if all_known:
        assert len(known) == len(rows), rows
    elif rows and not known:
        pytest.skip("nvidia-smi has no number for the memory of any process")
    return known


@pytest.mark.hardware
def test_the_cards_are_those_of_nvidia_smi() -> None:
    cards = LibNvml().cards()
    assert cards
    assert all(card.uuid and card.name for card in cards)
    assert sorted([card.uuid, card.name] for card in cards) == sorted(_smi("--query-gpu=uuid,name"))


@pytest.mark.hardware
def test_the_card_shares_its_memory_with_the_host() -> None:
    assert _the_gb10().memory is None


@pytest.mark.hardware
def test_the_memory_of_each_process_is_that_of_nvidia_smi() -> None:
    cards = LibNvml().cards()
    uuids = {card.index: card.uuid for card in cards}
    before = _smi_processes(all_known=_is_gb10(cards))
    ours = {(uuids[p.index], p.pid): p.used_bytes for p in LibNvml().processes()}
    after = _smi_processes(all_known=_is_gb10(cards))
    steady = {key: mib for key, mib in before.items() if after.get(key) == mib}
    if not steady:
        pytest.skip("no process uses the GPU")
    for key, mib in steady.items():
        used = ours[key]
        assert used is not None
        assert abs(used / 2**20 - mib) <= 1


@pytest.mark.hardware
def test_processes_of_the_gpu_fit_into_what_the_host_has_used() -> None:
    if sys.platform != "linux":
        pytest.skip("reads /proc/meminfo, which only Linux has")
    _the_gb10()
    memory = LinuxUMAProbe().read_meminfo()
    figures = [p.used_bytes for p in LibNvml().processes()]
    assert None not in figures
    assert sum(used or 0 for used in figures) <= memory.mem_total - memory.mem_available


_GB10 = Card(0, "GPU-0", "NVIDIA GB10", None)
_LAPTOP = Card(0, "GPU-0", "NVIDIA GeForce RTX 3080 Laptop GPU", (16 * 2**30, 0, 15 * 2**30))
_SECOND = Card(1, "GPU-1", "NVIDIA GeForce RTX 3080", (10 * 2**30, 0, 9 * 2**30))


def _pretend(
    monkeypatch: pytest.MonkeyPatch,
    *cards: Card,
    platform: str = "linux",
    smi_mib: str = "512",
    host_used: int = 2**30,
) -> list[str]:
    """A host with these cards and one process of 512 MiB on each; returns what was read."""
    reads: list[str] = []

    class Nvml:
        def cards(self) -> tuple[Card, ...]:
            return cards

        def processes(self) -> tuple[CardProcess, ...]:
            return tuple(CardProcess(card.index, 42, 512 * 2**20) for card in cards)

    class Host:
        def read_meminfo(self) -> MemInfo:
            reads.append("meminfo")
            return MemInfo(
                mem_total=2**37, mem_available=2**37 - host_used, swap_total=0, swap_free=0
            )

    def smi(query: str) -> list[list[str]]:
        reads.append(query)
        if query.startswith("--query-gpu"):
            return [[card.uuid or "", card.name or ""] for card in cards]
        return [[card.uuid or "", "42", smi_mib] for card in cards]

    module = sys.modules[__name__]
    monkeypatch.setattr(module, "LibNvml", Nvml)
    monkeypatch.setattr(module, "LinuxUMAProbe", Host)
    monkeypatch.setattr(module, "_smi", smi)
    monkeypatch.setattr(sys, "platform", platform)
    return reads


@pytest.mark.parametrize("platform", ["win32", "darwin"])
@pytest.mark.parametrize("card", [_GB10, _LAPTOP])
def test_meminfo_is_not_read_off_linux(
    monkeypatch: pytest.MonkeyPatch, platform: str, card: Card
) -> None:
    reads = _pretend(monkeypatch, card, platform=platform)
    with pytest.raises(pytest.skip.Exception, match="/proc/meminfo"):
        test_processes_of_the_gpu_fit_into_what_the_host_has_used()
    assert reads == []


@pytest.mark.parametrize("cards", [(_LAPTOP,), (_LAPTOP, _SECOND)])
def test_other_cards_pass_the_general_checks_and_skip_those_of_the_gb10(
    monkeypatch: pytest.MonkeyPatch, cards: tuple[Card, ...]
) -> None:
    reads = _pretend(monkeypatch, *cards)
    test_the_cards_are_those_of_nvidia_smi()
    test_the_memory_of_each_process_is_that_of_nvidia_smi()
    with pytest.raises(pytest.skip.Exception, match="only for a GB10"):
        test_the_card_shares_its_memory_with_the_host()
    with pytest.raises(pytest.skip.Exception, match="only for a GB10"):
        test_processes_of_the_gpu_fit_into_what_the_host_has_used()
    assert "meminfo" not in reads


def test_memory_without_a_number_is_skipped_but_not_on_a_gb10(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _pretend(monkeypatch, _LAPTOP, smi_mib="[N/A]")
    with pytest.raises(pytest.skip.Exception, match="no number"):
        test_the_memory_of_each_process_is_that_of_nvidia_smi()
    _pretend(monkeypatch, _GB10, smi_mib="[N/A]")
    with pytest.raises(AssertionError):
        test_the_memory_of_each_process_is_that_of_nvidia_smi()


def test_a_gb10_passes_every_check_without_a_skip(monkeypatch: pytest.MonkeyPatch) -> None:
    reads = _pretend(monkeypatch, _GB10)
    test_the_cards_are_those_of_nvidia_smi()
    test_the_card_shares_its_memory_with_the_host()
    test_the_memory_of_each_process_is_that_of_nvidia_smi()
    test_processes_of_the_gpu_fit_into_what_the_host_has_used()
    assert "meminfo" in reads


def test_a_gb10_still_fails_what_is_wrong(monkeypatch: pytest.MonkeyPatch) -> None:
    _pretend(monkeypatch, replace(_GB10, memory=(2**37, 0, 2**36)))
    with pytest.raises(AssertionError):
        test_the_card_shares_its_memory_with_the_host()
    _pretend(monkeypatch, _GB10, smi_mib="600")
    with pytest.raises(AssertionError):
        test_the_memory_of_each_process_is_that_of_nvidia_smi()
    _pretend(monkeypatch, _GB10, host_used=2**20)
    with pytest.raises(AssertionError):
        test_processes_of_the_gpu_fit_into_what_the_host_has_used()
    _pretend(monkeypatch, _GB10, _SECOND)
    with pytest.raises(ValueError, match="too many values"):
        test_the_card_shares_its_memory_with_the_host()
