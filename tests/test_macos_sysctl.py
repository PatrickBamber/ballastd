"""``sysctlbyname`` in this process: layouts, a missing key against an unreadable one."""

from __future__ import annotations

import ctypes
import errno
import struct
import subprocess
import sys
from typing import Any

import pytest

from ballastd.errors import ProbeError
from ballastd.probes.macos_sysctl import MacosSysctl
from ballastd.probes.macos_uma import parse_swap_counters

on_a_mac = pytest.mark.skipif(sys.platform != "darwin", reason="needs a real Mac")
SWAPINS = "vm.compressor.swapper.swapins_total"
SWAPOUTS = "vm.compressor.swapper.swapouts_total"


class Library:
    """``sysctlbyname`` over made-up bytes; a number stands for that ``errno``."""

    def __init__(self, *answers: bytes | int) -> None:
        self.answers = list(answers)
        self.names: list[bytes] = []

    def sysctlbyname(self, name: bytes, buffer: Any, size: Any, new: Any, new_size: int) -> int:
        assert (new, new_size) == (None, 0)
        self.names.append(name)
        answer = self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]
        if isinstance(answer, int):
            ctypes.set_errno(answer)
            return -1
        assert len(answer) <= size._obj.value
        ctypes.memmove(buffer, answer, len(answer))
        size._obj.value = len(answer)
        return 0


def reader(monkeypatch: pytest.MonkeyPatch, *answers: bytes | int) -> tuple[MacosSysctl, Library]:
    library = Library(*answers)
    monkeypatch.setattr("ballastd.probes.macos_sysctl._load", lambda: library)
    return MacosSysctl(), library


@pytest.mark.parametrize(
    ("raw", "value"),
    [
        (struct.pack("=i", 0), 0),
        (struct.pack("=i", 16384), 16384),
        (struct.pack("=q", 7), 7),
        (struct.pack("=q", 2**31 + 5), 2**31 + 5),
        (struct.pack("=q", 64 * 2**30), 64 * 2**30),
    ],
)
def test_integers_of_four_and_eight_bytes(
    monkeypatch: pytest.MonkeyPatch, raw: bytes, value: int
) -> None:
    sysctl, library = reader(monkeypatch, raw)
    assert sysctl.integer("hw.memsize") == value
    assert library.names == [b"hw.memsize"]


@pytest.mark.parametrize(
    "raw",
    [struct.pack("=i", -1), struct.pack("=q", -5), b"", b"\x01", bytes(32)],
)
def test_what_is_no_plain_number_is_refused(monkeypatch: pytest.MonkeyPatch, raw: bytes) -> None:
    sysctl, _ = reader(monkeypatch, raw)
    with pytest.raises(ProbeError):
        sysctl.integer("some.key")


def test_a_key_that_does_not_exist_is_none(monkeypatch: pytest.MonkeyPatch) -> None:
    sysctl, _ = reader(monkeypatch, errno.ENOENT)
    assert sysctl.integer("some.key") is None
    assert sysctl.text("some.key") is None
    assert sysctl.swap_usage() is None


@pytest.mark.parametrize("error", [errno.EPERM, errno.ENOMEM])
def test_any_other_failure_is_an_error(monkeypatch: pytest.MonkeyPatch, error: int) -> None:
    sysctl, _ = reader(monkeypatch, error)
    with pytest.raises(ProbeError):
        sysctl.integer("some.key")
    with pytest.raises(ProbeError):
        sysctl.text("some.key")
    with pytest.raises(ProbeError):
        sysctl.swap_usage()


def test_text_ends_before_the_nul(monkeypatch: pytest.MonkeyPatch) -> None:
    sysctl, _ = reader(monkeypatch, b"Apple M2 Max\0")
    assert sysctl.text("machdep.cpu.brand_string") == "Apple M2 Max"


def test_text_that_is_not_utf8_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    sysctl, _ = reader(monkeypatch, b"\xff\xfe\0")
    with pytest.raises(ProbeError):
        sysctl.text("some.key")


@pytest.mark.parametrize(("used", "expected"), [(0, 0), (60, 60), (101, 100)])
def test_swap_usage_is_total_and_used(
    monkeypatch: pytest.MonkeyPatch, used: int, expected: int
) -> None:
    raw = struct.pack("=QQQIi", 100, 100 - min(used, 100), used, 16384, 1)
    sysctl, library = reader(monkeypatch, raw)
    assert sysctl.swap_usage() == (100, expected)
    assert library.names == [b"vm.swapusage"]


@pytest.mark.parametrize("length", [0, 8, 31, 40])
def test_swap_usage_of_another_layout_is_refused(
    monkeypatch: pytest.MonkeyPatch, length: int
) -> None:
    sysctl, _ = reader(monkeypatch, bytes(length))
    with pytest.raises(ProbeError):
        sysctl.swap_usage()


def test_every_call_asks_the_kernel_again(monkeypatch: pytest.MonkeyPatch) -> None:
    sysctl, library = reader(monkeypatch, struct.pack("=i", 1), struct.pack("=i", 2))
    assert (sysctl.integer("a.key"), sysctl.integer("a.key")) == (1, 2)
    assert len(library.names) == 2


def test_only_a_mac_has_it(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "platform", "linux")
    with pytest.raises(ProbeError):
        MacosSysctl().integer("hw.memsize")


@on_a_mac
def test_real_memory_size() -> None:
    told = subprocess.run(
        ["/usr/sbin/sysctl", "-n", "hw.memsize"], capture_output=True, text=True, check=True
    )
    assert MacosSysctl().integer("hw.memsize") == int(told.stdout)


@on_a_mac
def test_real_unknown_key() -> None:
    assert MacosSysctl().integer("vm.ballastd_no_such_key") is None


@on_a_mac
@pytest.mark.parametrize(("key", "field"), [(SWAPINS, "in_bytes"), (SWAPOUTS, "out_bytes")])
def test_real_swap_keys_are_the_figures_of_vm_stat(key: str, field: str) -> None:
    def from_vm_stat() -> int:
        told = subprocess.run(["/usr/bin/vm_stat"], capture_output=True, text=True, check=True)
        return int(getattr(parse_swap_counters(told.stdout, 1), field))

    before = from_vm_stat()
    found = MacosSysctl().integer(key)
    after = from_vm_stat()
    if found is None:
        pytest.skip("this macOS has no such key")
    assert before <= found <= after
