"""Memory topology: physical pools and the memory domains that map onto them.

* A **pool** is a physical memory resource with its own availability counter:
  the single shared pool of a unified-memory (UMA) system, a discrete GPU's
  VRAM, or host RAM on a split-pool machine.
* A **domain** is what a workload declares charges against (e.g. ``host``,
  ``gpu0``, ``gpu0-gtt``). The topology maps every domain to exactly one pool.

On a UMA machine ``host`` and ``gpu0`` both map to the unified pool, so a
workload's host and GPU charges are summed against the same headroom; on a
discrete-GPU machine they land on separate pools. AMD GTT (GPU-mapped system
memory) is modelled as a ``gtt`` domain that maps to the host RAM pool.
"""

from __future__ import annotations

from collections.abc import Mapping
from enum import StrEnum
from typing import Annotated, Self, TypeAlias

from pydantic import BeforeValidator, Field, model_validator

from ballastd.errors import UnknownDomain, UnknownPool
from ballastd.strict import ByteCount, Identifier, NonEmptyStr, StrictModel, require_sequence

__all__ = [
    "DomainId",
    "DomainKind",
    "MemoryDomain",
    "MemoryPool",
    "PoolId",
    "PoolKind",
    "Topology",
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


class MemoryPool(StrictModel):
    id: Identifier
    kind: Annotated[PoolKind, Field(strict=False)]
    capacity_bytes: ByteCount
    device: NonEmptyStr | None = None
    """Device selector for VRAM pools, e.g. ``nvidia:0`` or a PCI bus id."""

    @model_validator(mode="after")
    def _device_matches_kind(self) -> Self:
        if self.kind is PoolKind.VRAM and self.device is None:
            raise ValueError(f"vram pool {self.id!r} must name its device")
        if self.kind is PoolKind.RAM and self.device is not None:
            raise ValueError(f"ram pool {self.id!r} must not name a device")
        return self


class MemoryDomain(StrictModel):
    id: Identifier
    kind: Annotated[DomainKind, Field(strict=False)]
    pool: Identifier


class Topology(StrictModel):
    """Validated mapping of memory domains to pools for one host."""

    pools: Annotated[tuple[MemoryPool, ...], BeforeValidator(require_sequence), Field(min_length=1)]
    domains: Annotated[
        tuple[MemoryDomain, ...], BeforeValidator(require_sequence), Field(min_length=1)
    ]

    @model_validator(mode="after")
    def _check_consistency(self) -> Self:
        pool_ids = [p.id for p in self.pools]
        if len(set(pool_ids)) != len(pool_ids):
            raise ValueError("pool ids must be unique")
        domain_ids = [d.id for d in self.domains]
        if len(set(domain_ids)) != len(domain_ids):
            raise ValueError("domain ids must be unique")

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
    def unified(cls, *, capacity_bytes: int, gpu_domains: tuple[str, ...] = ("gpu0",)) -> Self:
        """A UMA host: one ``unified`` pool shared by ``host`` and every GPU domain."""
        return cls.model_validate(
            {
                "pools": [{"id": "unified", "kind": "unified", "capacity_bytes": capacity_bytes}],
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
        vram: Mapping[str, tuple[str, int]],
        gtt_domains: Mapping[str, str] | None = None,
    ) -> Self:
        """A discrete-GPU host.

        ``vram`` maps a device domain id to ``(device selector, capacity_bytes)``;
        each gets its own VRAM pool named ``<domain>-vram``. ``gtt_domains`` maps
        optional GTT domain ids onto the RAM pool (value is a label only).
        """
        pools: list[dict[str, object]] = [{"id": "ram", "kind": "ram", "capacity_bytes": ram_bytes}]
        domains: list[dict[str, object]] = [{"id": "host", "kind": "host", "pool": "ram"}]
        for domain_id, (device, capacity) in vram.items():
            pool_id = f"{domain_id}-vram"
            pools.append(
                {"id": pool_id, "kind": "vram", "capacity_bytes": capacity, "device": device}
            )
            domains.append({"id": domain_id, "kind": "device", "pool": pool_id})
        for gtt_id in gtt_domains or {}:
            domains.append({"id": gtt_id, "kind": "gtt", "pool": "ram"})
        return cls.model_validate({"pools": pools, "domains": domains})
