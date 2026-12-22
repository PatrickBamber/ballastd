"""Per-process memory of AMD GPUs from DRM fdinfo (Linux 5.19 and later).

Every file descriptor a process has open on ``/dev/dri/*`` describes itself in
``/proc/<pid>/fdinfo/<fd>`` (``Documentation/gpu/drm-usage-stats.rst``). The
figures belong to the DRM *client*, not to the descriptor: duplicated and
inherited descriptors repeat them, so a client is identified by
``(drm-pdev, drm-client-id)`` and counted once.

Two clients can also map the same buffer (dma-buf, HIP IPC), and each then
reports all of it. Kernels that say how much is shared (``drm-shared-<region>``)
let it be left out. Usage only ever lowers what a workload still owes, so a
figure that is too low is safe and one that is too high is not.
"""

from dataclasses import dataclass, replace
from pathlib import Path

from ballastd.probes.linux_uma import count

__all__ = ["DrmClient", "DrmFdinfoProbe", "parse_fdinfo"]

_DRIVER = "amdgpu"
_UNITS = {"B": 1, "KiB": 2**10, "MiB": 2**20, "GiB": 2**30}


@dataclass(frozen=True, slots=True)
class DrmClient:
    """What one amdgpu client holds on one card and shares with no other client."""

    pdev: str
    client_id: int
    vram_bytes: int
    gtt_bytes: int

    @property
    def key(self) -> tuple[str, int]:
        return self.pdev, self.client_id

    def lower_of(self, other: "DrmClient") -> "DrmClient":
        """The same client seen twice: what it held both times."""
        return replace(
            self,
            vram_bytes=min(self.vram_bytes, other.vram_bytes),
            gtt_bytes=min(self.gtt_bytes, other.gtt_bytes),
        )


def _size(raw: str) -> int:
    value, *unit = raw.split()
    if len(unit) > 1:
        raise ValueError(raw)
    return count(value) * _UNITS[unit[0] if unit else "B"]


def _unshared(fields: dict[str, str], region: str) -> int:
    """Resident bytes of ``region`` (``drm-memory-*`` is amdgpu's alias) that are not shared."""
    raw = fields.get(f"drm-memory-{region}", fields.get(f"drm-resident-{region}"))
    if raw is None:
        raise KeyError(f"drm-memory-{region}")
    return max(0, _size(raw) - _size(fields.get(f"drm-shared-{region}", "0")))


def parse_fdinfo(text: str) -> DrmClient | None:
    """The amdgpu client an fdinfo file describes, or ``None`` if it describes none.

    Raises :class:`ValueError` or :class:`KeyError` for an amdgpu client whose
    identity or memory cannot be told.
    """
    fields: dict[str, str] = {}
    for line in text.splitlines():
        key, separator, value = line.partition(":")
        if separator and key.startswith("drm-"):
            fields[key.strip()] = value.strip()
    if fields.get("drm-driver") != _DRIVER:
        return None
    pdev = fields["drm-pdev"].lower()
    if not pdev:
        raise ValueError("drm-pdev")
    return DrmClient(
        pdev=pdev,
        client_id=count(fields["drm-client-id"]),
        vram_bytes=_unshared(fields, "vram"),
        gtt_bytes=_unshared(fields, "gtt"),
    )


class DrmFdinfoProbe:
    def __init__(self, proc_root: Path = Path("/proc")) -> None:
        self.root = Path(proc_root)

    def read_clients(self, pid: int) -> tuple[DrmClient, ...] | None:
        """Every amdgpu client ``pid`` has open, each once; ``None`` if that is unknown.

        A process that has ended holds nothing, and neither does a descriptor
        closed meanwhile. Reading another process's fdinfo needs ptrace access
        (usually the same user), and without it, or if a client cannot be parsed,
        the answer is unknown, never zero.
        """
        directory = self.root / str(int(pid)) / "fdinfo"
        clients: dict[tuple[str, int], DrmClient] = {}
        try:
            for entry in directory.iterdir():
                try:
                    text = entry.read_text(encoding="ascii", errors="replace")
                except (FileNotFoundError, ProcessLookupError):
                    continue
                client = parse_fdinfo(text)
                if client is not None:
                    seen = clients.get(client.key)
                    clients[client.key] = client if seen is None else client.lower_of(seen)
        except (FileNotFoundError, ProcessLookupError):
            return ()
        except (OSError, KeyError, ValueError):
            return None
        return tuple(clients.values())
