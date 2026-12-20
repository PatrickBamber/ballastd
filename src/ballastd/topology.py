"""Memory topology: physical pools and the memory domains that map onto them.

* A **pool** is a physical memory resource with its own availability counter:
  the single shared pool of a unified-memory (UMA) system, a discrete GPU's
  VRAM, or host RAM on a split-pool machine. Each pool carries a **safety
  floor**: headroom that admission must always leave free (``Floor`` in the
  formal model).
* A **domain** is what a workload declares charges against (e.g. ``host``,
  ``gpu0``, ``gpu0-gtt``). The topology maps every domain to exactly one pool.

On a UMA machine ``host`` and ``gpu0`` both map to the unified pool, so a
workload's host and GPU charges are summed against the same headroom; on a
discrete-GPU machine they land on separate pools. AMD GTT (GPU-mapped system
memory) is modelled as a ``gtt`` domain that maps to the host RAM pool and
names the device it belongs to.
"""

from __future__ import annotations

from collections.abc import Mapping
from enum import StrEnum
from typing import Annotated, Self, TypeAlias

from pydantic import BeforeValidator, Field, model_validator

from ballastd.errors import UnknownDomain, UnknownPool
from ballastd.strict import (
    ByteCount,
    Identifier,
    PositiveByteCount,
    SafeText,
    StrictModel,
    enum_input,
    require_sequence,
)

__all__ = [
    "DomainId",
    "DomainKind",
    "MemoryDomain",
    "MemoryPool",
    "PoolId",
    "PoolKind",
    "Topology",
    "normalize_device",
]

#: Plain aliases used by the pure-logic modules (validated as ``Identifier`` at the edge).
PoolId: TypeAlias = str
DomainId: TypeAlias = str


class PoolKind(StrEnum):
    UNIFIED = "unified"
    """CPU and accelerators share one physical pool (UMA)."""
    VRAM = "vram"
    """Dedicated device memory of a discrete GPU."""
    RAM = "ram"
    """Host system RAM on a split-pool (discrete GPU) machine."""


class DomainKind(StrEnum):
    HOST = "host"
    """Ordinary process memory (anonymous + page cache attributable to the workload)."""
    DEVICE = "device"
    """Accelerator-local allocations (CUDA/HIP device memory)."""
    GTT = "gtt"
    """AMD GPU-mapped system memory: consumes host RAM."""


#: Which pool kinds a domain kind may map onto.
_ALLOWED_POOLS: Mapping[DomainKind, frozenset[PoolKind]] = {
    DomainKind.HOST: frozenset({PoolKind.RAM, PoolKind.UNIFIED}),
    DomainKind.DEVICE: frozenset({PoolKind.VRAM, PoolKind.UNIFIED}),
    DomainKind.GTT: frozenset({PoolKind.RAM, PoolKind.UNIFIED}),
}


def normalize_device(selector: str) -> str:
    """Canonical form of a device selector, used to detect aliases of one device."""
    return selector.strip().lower()


class MemoryPool(StrictModel):
    id: Identifier
    kind: Annotated[PoolKind, Field(strict=False), BeforeValidator(enum_input)]
    capacity_bytes: PositiveByteCount
    floor_bytes: ByteCount
    """Safety floor: admission and startup always leave at least this much headroom."""
    device: SafeText | None = None
    """Device selector for VRAM pools, e.g. ``nvidia:0`` or a PCI bus id."""

    @model_validator(mode="after")
    def _check(self) -> Self:
        if self.kind is PoolKind.VRAM and self.device is None:
            raise ValueError(f"vram pool {self.id!r} must name its device")
        if self.kind is PoolKind.RAM and self.device is not None:
            raise ValueError(f"ram pool {self.id!r} must not name a device")
        if self.floor_bytes >= self.capacity_bytes:
            raise ValueError(f"pool {self.id!r}: floor_bytes must be below capacity_bytes")
        return self


class MemoryDomain(StrictModel):
    id: Identifier
    kind: Annotated[DomainKind, Field(strict=False), BeforeValidator(enum_input)]
    pool: Identifier
    device: SafeText | None = None
    """Device this domain belongs to (GPU and GTT domains); lets probes attribute usage."""

    @model_validator(mode="after")
    def _check(self) -> Self:
        if self.kind is DomainKind.HOST and self.device is not None:
            raise ValueError(f"host domain {self.id!r} must not name a device")
        return self


class Topology(StrictModel):
    """Validated mapping of memory domains to pools for one host."""

    pools: Annotated[
        Annotated[tuple[MemoryPool, ...], Field(min_length=1)], BeforeValidator(require_sequence)
    ]
    domains: Annotated[
        Annotated[tuple[MemoryDomain, ...], Field(min_length=1)],
        BeforeValidator(require_sequence),
    ]

    @model_validator(mode="after")
    def _check_consistency(self) -> Self:
        pool_ids = [p.id for p in self.pools]
        if len(set(pool_ids)) != len(pool_ids):
            raise ValueError("pool ids must be unique")
        domain_ids = [d.id for d in self.domains]
        if len(set(domain_ids)) != len(domain_ids):
            raise ValueError("domain ids must be unique")

        devices = [normalize_device(p.device) for p in self.pools if p.device is not None]
        if len(set(devices)) != len(devices):
            raise ValueError("two pools name the same physical device")

        kinds = {p.id: p.kind for p in self.pools}
        unified = [p for p in self.pools if p.kind is PoolKind.UNIFIED]
        ram = [p for p in self.pools if p.kind is PoolKind.RAM]
        if len(unified) > 1:
            raise ValueError("a host has at most one unified pool")
        if unified and ram:
            raise ValueError("a unified-memory host has no separate ram pool")
        if len(ram) > 1:
            raise ValueError("a host has at most one ram pool")

        for domain in self.domains:
            if domain.pool not in kinds:
                raise ValueError(f"domain {domain.id!r} maps to unknown pool {domain.pool!r}")
            if kinds[domain.pool] not in _ALLOWED_POOLS[domain.kind]:
                raise ValueError(
                    f"domain {domain.id!r} of kind {domain.kind.value!r} cannot map to "
                    f"pool {domain.pool!r} of kind {kinds[domain.pool].value!r}"
                )
        return self

    # -- queries ------------------------------------------------------------------

    def pool(self, pool_id: PoolId) -> MemoryPool:
        for p in self.pools:
            if p.id == pool_id:
                return p
        raise UnknownPool(pool_id)

    def pool_of(self, domain_id: DomainId) -> PoolId:
        for d in self.domains:
            if d.id == domain_id:
                return d.pool
        raise UnknownDomain(domain_id)

    @property
    def pool_ids(self) -> tuple[PoolId, ...]:
        return tuple(p.id for p in self.pools)

    @property
    def domain_ids(self) -> tuple[DomainId, ...]:
        return tuple(d.id for d in self.domains)

    @property
    def is_unified(self) -> bool:
        return any(p.kind is PoolKind.UNIFIED for p in self.pools)

    def aggregate_by_pool(self, per_domain: Mapping[DomainId, int]) -> dict[PoolId, int]:
        """Sum per-domain byte counts into per-pool totals (domains sharing a pool add up)."""
        totals: dict[PoolId, int] = {}
        for domain_id, amount in per_domain.items():
            pool_id = self.pool_of(domain_id)
            totals[pool_id] = totals.get(pool_id, 0) + amount
        return totals

    # -- constructors for common shapes ------------------------------------------------

    @classmethod
    def unified(
        cls,
        *,
        capacity_bytes: int,
        floor_bytes: int,
        gpu_domains: tuple[str, ...] = ("gpu0",),
    ) -> Self:
        """A UMA host: one ``unified`` pool shared by ``host`` and every GPU domain."""
        return cls.model_validate(
            {
                "pools": [
                    {
                        "id": "unified",
                        "kind": "unified",
                        "capacity_bytes": capacity_bytes,
                        "floor_bytes": floor_bytes,
                    }
                ],
                "domains": [
                    {"id": "host", "kind": "host", "pool": "unified"},
                    *({"id": g, "kind": "device", "pool": "unified"} for g in gpu_domains),
                ],
            }
        )

    @classmethod
    def split(
        cls,
        *,
        ram_bytes: int,
        ram_floor_bytes: int,
        vram: Mapping[str, tuple[str, int, int]],
        gtt_domains: Mapping[str, str] | None = None,
    ) -> Self:
        """A discrete-GPU host.

        ``vram`` maps a device domain id to ``(device selector, capacity, floor)``;
        each gets its own VRAM pool named ``<domain>-vram``. ``gtt_domains`` maps
        GTT domain ids to the device selector they belong to; they charge the RAM pool.
        """
        pools: list[dict[str, object]] = [
            {
                "id": "ram",
                "kind": "ram",
                "capacity_bytes": ram_bytes,
                "floor_bytes": ram_floor_bytes,
            }
        ]
        domains: list[dict[str, object]] = [{"id": "host", "kind": "host", "pool": "ram"}]
        for domain_id, (device, capacity, floor) in vram.items():
            pool_id = f"{domain_id}-vram"
            pools.append(
                {
                    "id": pool_id,
                    "kind": "vram",
                    "capacity_bytes": capacity,
                    "floor_bytes": floor,
                    "device": device,
                }
            )
            domains.append({"id": domain_id, "kind": "device", "pool": pool_id, "device": device})
        for gtt_id, device in (gtt_domains or {}).items():
            domains.append({"id": gtt_id, "kind": "gtt", "pool": "ram", "device": device})
        return cls.model_validate({"pools": pools, "domains": domains})
