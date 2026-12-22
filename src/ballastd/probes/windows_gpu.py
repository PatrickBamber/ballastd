"""GPU memory on Windows: adapters from the registry, usage from PDH counters.

Three sources are joined, none of which needs a vendor library, so AMD, NVIDIA and
Intel cards work alike:

* The display class key names every adapter driver and its VRAM size
  (``HardwareInformation.qwMemorySize``). ``Win32_VideoController.AdapterRAM`` is
  capped at 4 GiB and is not used. Entries of cards that were removed stay there.
* ``\\GPU Adapter Memory`` and ``\\GPU Process Memory`` count dedicated bytes per
  adapter and per process, but name an adapter only by its LUID, which changes
  with every boot.
* ``HKLM\\SOFTWARE\\Microsoft\\DirectX`` maps the LUID of a present adapter to its
  description, the same text as the class key's ``DriverDesc``.

Without the last one the counters can still be attributed if the host has a single
adapter. Otherwise usage is *unavailable*: :meth:`WindowsGpuProbe.read_gpu_memory`
raises instead of reporting an occupied card as free, because admission relies on
it. :meth:`WindowsGpuProbe.inventory` serves ``init`` and ``doctor``, which only need
sizes, and reports zero usage with a warning.
"""

from __future__ import annotations

import ctypes
import importlib
import re
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, replace
from typing import Any, Final, Protocol

from ballastd.errors import ProbeError
from ballastd.probes.nvml import NvmlProbe
from ballastd.probes.protocol import (
    GpuMemory,
    GpuMemoryProbe,
    GpuProcessMemory,
    GpuProcessProbe,
    GpuVendor,
)
from ballastd.win32 import load_library

__all__ = [
    "MIN_DISCRETE_VRAM",
    "Adapter",
    "CounterSource",
    "DirectXAdapter",
    "PdhCounters",
    "Sample",
    "WindowsGpuProbe",
    "match_adapters",
    "parse_adapter_instance",
    "parse_number",
    "parse_process_instance",
    "parse_vendor",
    "read_class_adapters",
    "read_directx_adapters",
]

DISPLAY_CLASS_KEY: Final = (
    r"SYSTEM\CurrentControlSet\Control\Class\{4d36e968-e325-11ce-bfc1-08002be10318}"
)
DIRECTX_KEY: Final = r"SOFTWARE\Microsoft\DirectX"

ADAPTER_DEDICATED: Final = r"\GPU Adapter Memory(*)\Dedicated Usage"
PROCESS_LOCAL: Final = r"\GPU Process Memory(*)\Local Usage"
PROCESS_DEDICATED: Final = r"\GPU Process Memory(*)\Dedicated Usage"

MIN_DISCRETE_VRAM: Final = 1024**3
"""Integrated GPUs reserve a small carve-out of RAM; less than this is not a VRAM pool."""

PDH_FMT_LARGE: Final = 0x0000_0400
PDH_OK: Final = 0
PDH_VALID_DATA: Final = frozenset({0x0000_0000, 0x0000_0001})
PDH_NO_INSTANCE: Final = 0x8000_07D1
PDH_MORE_DATA: Final = 0x8000_07D2

_VENDOR_IDS: Final[Mapping[int, GpuVendor]] = {
    0x1002: GpuVendor.AMD,
    0x10DE: GpuVendor.NVIDIA,
    0x8086: GpuVendor.INTEL,
}
_VENDOR_WORDS: Final = (
    (GpuVendor.NVIDIA, re.compile(r"\bnvidia\b", re.IGNORECASE)),
    (GpuVendor.AMD, re.compile(r"\b(amd|radeon|advanced micro devices)\b", re.IGNORECASE)),
    (GpuVendor.INTEL, re.compile(r"\bintel\b", re.IGNORECASE)),
)
_PCI_VENDOR = re.compile(r"\bVEN_([0-9A-F]{4})\b", re.IGNORECASE)
_LUID = r"luid_0x([0-9A-F]{1,8})_0x([0-9A-F]{1,8})_phys_\d+(?:#\d+)?"
_ADAPTER_INSTANCE = re.compile(_LUID, re.IGNORECASE)
_PROCESS_INSTANCE = re.compile(r"pid_(\d+)_" + _LUID, re.IGNORECASE)

Sample = tuple[str, int | None]
"""A counter instance and its value (``None``: the counter had no valid value)."""


@dataclass(frozen=True, slots=True)
class Adapter:
    """A display adapter's driver entry; ``luid`` is set once its counters are known."""

    name: str
    vendor: GpuVendor
    vram_total: int
    luid: int | None = None

    @property
    def discrete(self) -> bool:
        return self.vram_total >= MIN_DISCRETE_VRAM


@dataclass(frozen=True, slots=True)
class DirectXAdapter:
    name: str
    luid: int


def parse_number(value: object) -> int | None:
    """A positive registry number, also if a driver stored its bytes (``REG_BINARY``)."""
    if isinstance(value, bytes):
        value = int.from_bytes(value, "little")
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        return None
    return value


def parse_vendor(*texts: object) -> GpuVendor | None:
    """The vendor from a PCI id (``PCI\\VEN_1002&...``) or, failing that, from a name."""
    names: list[str] = [text for text in texts if isinstance(text, str)]
    for text in names:
        if match := _PCI_VENDOR.search(text):
            return _VENDOR_IDS.get(int(match[1], 16))
    for text in names:
        for vendor, words in _VENDOR_WORDS:
            if words.search(text):
                return vendor
    return None


def _luid(high: str, low: str) -> int:
    return int(high, 16) << 32 | int(low, 16)


def parse_adapter_instance(name: str) -> int | None:
    """The LUID in ``luid_0x00000000_0x0000C1A2_phys_0``."""
    match = _ADAPTER_INSTANCE.fullmatch(name)
    return None if match is None else _luid(match[1], match[2])


def parse_process_instance(name: str) -> tuple[int, int] | None:
    """PID and LUID in ``pid_1234_luid_0x00000000_0x0000C1A2_phys_0``."""
    match = _PROCESS_INSTANCE.fullmatch(name)
    if match is None or int(match[1]) == 0:
        return None
    return int(match[1]), _luid(match[2], match[3])


def _load_winreg() -> Any:
    try:
        return importlib.import_module("winreg")
    except ImportError as exc:
        raise ProbeError("the Windows registry is not available on this host") from exc


def _subkeys(registry: Any, path: str) -> Iterator[tuple[str, Mapping[str, object]]]:
    """Every readable subkey of an HKLM key with its values, in name order."""
    access = registry.KEY_READ | registry.KEY_WOW64_64KEY
    with registry.OpenKey(registry.HKEY_LOCAL_MACHINE, path, 0, access) as parent:
        names: list[str] = []
        while True:
            try:
                names.append(str(registry.EnumKey(parent, len(names))))
            except OSError:
                break
        for name in sorted(names):
            values: dict[str, object] = {}
            try:
                with registry.OpenKey(parent, name, 0, access) as key:
                    while True:
                        label, value, _ = registry.EnumValue(key, len(values))
                        values[str(label)] = value
            except OSError:
                pass
            yield name, values


def read_class_adapters(registry: Any) -> tuple[Adapter, ...]:
    """Every GPU driver entry, including integrated GPUs and cards no longer present."""
    adapters = []
    try:
        for key, values in _subkeys(registry, DISPLAY_CLASS_KEY):
            name = values.get("DriverDesc")
            if not key.isdecimal() or not isinstance(name, str) or not name.strip():
                continue
            vendor = parse_vendor(values.get("MatchingDeviceId"), values.get("ProviderName"), name)
            if vendor is None:
                continue
            size = parse_number(values.get("HardwareInformation.qwMemorySize"))
            if size is None:
                size = parse_number(values.get("HardwareInformation.MemorySize"))
            adapters.append(Adapter(name.strip(), vendor, size or 0))
    except OSError as exc:
        raise ProbeError(f"cannot read display adapters from the registry: {exc}") from exc
    return tuple(adapters)


def read_directx_adapters(registry: Any) -> tuple[DirectXAdapter, ...]:
    """The LUIDs DirectX recorded, possibly stale; empty if this host has no such key."""
    adapters = []
    try:
        for _, values in _subkeys(registry, DIRECTX_KEY):
            name, luid = values.get("Description"), parse_number(values.get("AdapterLuid"))
            if isinstance(name, str) and luid is not None:
                adapters.append(DirectXAdapter(name.strip(), luid))
    except OSError:
        return ()
    return tuple(adapters)


def match_adapters(
    adapters: Sequence[Adapter],
    directx: Iterable[DirectXAdapter],
    dedicated: Mapping[int, int],
) -> tuple[Adapter, ...]:
    """The adapters present now, each with the LUID its counters use.

    ``dedicated`` is the dedicated memory in use per live LUID. If no name matches
    a live LUID, a sole adapter owns the only LUID (or the only one with memory in use);
    anything else is ambiguous, and the adapters are returned without a LUID.
    """
    live: dict[str, list[int]] = {}
    for entry in directx:
        luids = live.setdefault(entry.name.casefold(), [])
        if entry.luid in dedicated and entry.luid not in luids:
            luids.append(entry.luid)
    present = []
    for adapter in adapters:
        luids = sorted(live.get(adapter.name.casefold(), ()))
        if luids:
            live[adapter.name.casefold()] = luids[1:]
            present.append(replace(adapter, luid=luids[0]))
    if present:
        return tuple(present)
    candidates = [luid for luid, used in dedicated.items() if used] or list(dedicated)
    if len(adapters) == 1 and len(candidates) == 1:
        return (replace(adapters[0], luid=candidates[0]),)
    return tuple(adapters)


class CounterSource(Protocol):
    def read(self, paths: Sequence[str]) -> Mapping[str, tuple[Sample, ...] | None]:
        """Every instance of each wildcard counter path, all from one collection.

        ``None`` marks a counter this host does not have.
        """
        ...


class _CounterValue(ctypes.Structure):
    _fields_ = [("CStatus", ctypes.c_uint32), ("largeValue", ctypes.c_int64)]


class CounterItem(ctypes.Structure):
    """``PDH_FMT_COUNTERVALUE_ITEM_W`` with the ``PDH_FMT_LARGE`` member of its union."""

    _fields_ = [("szName", ctypes.c_wchar_p), ("FmtValue", _CounterValue)]


_STATUS = ctypes.c_uint32
_PDH_PROTOTYPES: Final[Mapping[str, tuple[Any, ...]]] = {
    "PdhOpenQueryW": (ctypes.c_wchar_p, ctypes.c_size_t, ctypes.c_void_p),
    "PdhAddEnglishCounterW": (
        ctypes.c_void_p,
        ctypes.c_wchar_p,
        ctypes.c_size_t,
        ctypes.c_void_p,
    ),
    "PdhCollectQueryData": (ctypes.c_void_p,),
    "PdhGetFormattedCounterArrayW": (
        ctypes.c_void_p,
        ctypes.c_uint32,
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.c_void_p,
    ),
    "PdhCloseQuery": (ctypes.c_void_p,),
}
_ARRAY_ATTEMPTS: Final = 5


class PdhCounters:
    """Counters by their English names, whatever the display language (``pdh.dll``)."""

    def __init__(self, load: Callable[[str], Any] = load_library) -> None:
        self._load = load
        self._library: Any = None

    def _dll(self) -> Any:
        if self._library is None:
            try:
                library = self._load("pdh")
                for name, argtypes in _PDH_PROTOTYPES.items():
                    function = getattr(library, name)
                    function.restype = _STATUS
                    function.argtypes = argtypes
            except (OSError, AttributeError) as exc:
                raise ProbeError(f"performance counters are not available: {exc}") from exc
            self._library = library
        return self._library

    def read(self, paths: Sequence[str]) -> Mapping[str, tuple[Sample, ...] | None]:
        dll = self._dll()
        query = ctypes.c_void_p()
        status = dll.PdhOpenQueryW(None, 0, ctypes.byref(query))
        if status != PDH_OK:
            raise ProbeError(f"PdhOpenQuery failed (0x{status:08X})")
        try:
            counters: dict[str, ctypes.c_void_p] = {}
            for path in paths:
                counter = ctypes.c_void_p()
                if dll.PdhAddEnglishCounterW(query, path, 0, ctypes.byref(counter)) == PDH_OK:
                    counters[path] = counter
            if counters:
                status = dll.PdhCollectQueryData(query)
                if status != PDH_OK:
                    raise ProbeError(f"PdhCollectQueryData failed (0x{status:08X})")
            return {
                path: self._samples(dll, counters[path]) if path in counters else None
                for path in paths
            }
        finally:
            dll.PdhCloseQuery(query)

    @staticmethod
    def _samples(dll: Any, counter: ctypes.c_void_p) -> tuple[Sample, ...] | None:
        size, count = ctypes.c_uint32(0), ctypes.c_uint32(0)
        buffer: Any = None
        for _ in range(_ARRAY_ATTEMPTS):
            status = dll.PdhGetFormattedCounterArrayW(
                counter, PDH_FMT_LARGE, ctypes.byref(size), ctypes.byref(count), buffer
            )
            if status == PDH_MORE_DATA:
                buffer = ctypes.create_string_buffer(size.value)
                continue
            if status == PDH_NO_INSTANCE:
                return ()
            if status != PDH_OK:
                return None
            if buffer is None:
                return ()
            items = ctypes.cast(buffer, ctypes.POINTER(CounterItem))
            return tuple(_sample(items[index]) for index in range(count.value))
        raise ProbeError("performance counter instances keep changing")


def _sample(item: CounterItem) -> Sample:
    value = item.FmtValue
    valid = value.CStatus in PDH_VALID_DATA and value.largeValue >= 0
    return str(item.szName), int(value.largeValue) if valid else None


def _dedicated_by_luid(samples: Iterable[Sample]) -> dict[int, int]:
    used: dict[int, int] = {}
    for name, value in samples:
        luid = parse_adapter_instance(name)
        if luid is None:
            continue
        if value is None:
            raise ProbeError(f"no valid memory counter for GPU {name}")
        used[luid] = used.get(luid, 0) + value
    return used


def _process_usage(
    local: tuple[Sample, ...] | None, dedicated: tuple[Sample, ...] | None
) -> dict[tuple[int, int], int | None]:
    """Bytes per ``(pid, LUID)``: resident memory, or allocated where that is unknown."""
    if local is None and dedicated is None:
        raise ProbeError("per-process GPU memory counters are not available")
    usage: dict[tuple[int, int], int | None] = {}
    for samples in (dedicated, local):
        totals: dict[tuple[int, int], int | None] = {}
        for name, value in samples or ():
            key = parse_process_instance(name)
            if key is None:
                continue
            seen = totals.get(key, 0)
            totals[key] = None if value is None or seen is None else seen + value
        for key, total in totals.items():
            if total is not None or key not in usage:
                usage[key] = total
    return usage


@dataclass(frozen=True, slots=True)
class _Card:
    memory: GpuMemory
    luid: int


class WindowsGpuProbe:
    """Discrete GPUs with their dedicated memory, in total and per process.

    ``nvidia`` is asked only if Windows itself lists no NVIDIA card: one in compute
    mode (TCC) has no display adapter counters, but NVML serves it.
    """

    def __init__(
        self,
        *,
        registry: Callable[[], Any] = _load_winreg,
        counters: CounterSource | None = None,
        nvidia: GpuMemoryProbe | None = None,
        nvidia_processes: GpuProcessProbe | None = None,
    ) -> None:
        self._registry = registry
        self._counters = counters or PdhCounters()
        self._nvidia = nvidia or NvmlProbe()
        self._nvidia_processes = nvidia_processes or NvmlProbe()

    def read_gpu_memory(self) -> tuple[GpuMemory, ...]:
        cards, _ = self._cards((ADAPTER_DEDICATED,))
        found = tuple(card.memory for card in cards)
        return found + self._other_nvidia(found)

    def read_gpu_process_memory(self) -> tuple[GpuProcessMemory, ...]:
        cards, samples = self._cards((ADAPTER_DEDICATED, PROCESS_LOCAL, PROCESS_DEDICATED))
        rows: list[GpuProcessMemory] = []
        if cards:
            of_luid = {card.luid: card.memory for card in cards}
            usage = _process_usage(samples[PROCESS_LOCAL], samples[PROCESS_DEDICATED])
            for (pid, luid), used in sorted(usage.items()):
                gpu = of_luid.get(luid)
                if gpu is not None and used != 0:
                    rows.append(
                        GpuProcessMemory(
                            vendor=gpu.vendor, index=gpu.index, pid=pid, used_bytes=used
                        )
                    )
        if not any(card.memory.vendor is GpuVendor.NVIDIA for card in cards):
            rows.extend(self._nvidia_processes.read_gpu_process_memory())
        return tuple(rows)

    def inventory(self) -> tuple[tuple[GpuMemory, ...], tuple[str, ...]]:
        """The installed discrete GPUs and what could not be read about them."""
        warnings: list[str] = []
        found: tuple[GpuMemory, ...] = ()
        try:
            adapters = read_class_adapters(self._registry())
            try:
                cards, _ = self._cards((ADAPTER_DEDICATED,))
                found = tuple(card.memory for card in cards)
                missing = [a.name for a in adapters if a.discrete]
                for card in cards:
                    missing.remove(str(card.memory.name))
                warnings.extend(f"{name} has a driver but is not active" for name in missing)
            except ProbeError as exc:
                warnings.append(f"{exc}; GPU usage is shown as zero")
                found = tuple(_memory(adapter, index, 0) for adapter, index in _numbered(adapters))
        except ProbeError as exc:
            warnings.append(str(exc))
        try:
            found += self._other_nvidia(found)
        except ProbeError as exc:
            warnings.append(str(exc))
        return found, tuple(warnings)

    def _other_nvidia(self, found: tuple[GpuMemory, ...]) -> tuple[GpuMemory, ...]:
        if any(gpu.vendor is GpuVendor.NVIDIA for gpu in found):
            return ()
        return self._nvidia.read_gpu_memory()

    def _cards(
        self, paths: Sequence[str]
    ) -> tuple[tuple[_Card, ...], Mapping[str, tuple[Sample, ...] | None]]:
        registry = self._registry()
        adapters = read_class_adapters(registry)
        if not any(adapter.discrete for adapter in adapters):
            return (), dict.fromkeys(paths, ())
        samples = self._counters.read(paths)
        adapter_samples = samples[ADAPTER_DEDICATED]
        if adapter_samples is None:
            raise ProbeError("GPU adapter memory counters are not available")
        dedicated = _dedicated_by_luid(adapter_samples)
        cards = []
        for adapter, index in _numbered(
            match_adapters(adapters, read_directx_adapters(registry), dedicated)
        ):
            if adapter.luid is None:
                raise ProbeError(f"cannot tell which GPU memory counters are {adapter.name}'s")
            used = min(dedicated[adapter.luid], adapter.vram_total)
            cards.append(_Card(_memory(adapter, index, used), adapter.luid))
        return tuple(cards), samples


def _numbered(adapters: Iterable[Adapter]) -> Iterator[tuple[Adapter, int]]:
    """Discrete adapters with their index among those of the same vendor."""
    seen: dict[GpuVendor, int] = {}
    for adapter in adapters:
        if adapter.discrete:
            index = seen.get(adapter.vendor, 0)
            seen[adapter.vendor] = index + 1
            yield adapter, index


def _memory(adapter: Adapter, index: int, used: int) -> GpuMemory:
    return GpuMemory(
        vendor=adapter.vendor,
        index=index,
        name=adapter.name,
        vram_total=adapter.vram_total,
        vram_used=used,
    )
