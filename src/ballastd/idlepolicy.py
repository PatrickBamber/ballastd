"""Which idle workloads ``ballast optimise`` offers to stop. Pure, and made to be replaced.

An :class:`OptimisePolicy` is asked only about workloads that are proven idle and not pinned,
and can only hold one back. So no policy, however wrong, makes Optimise stop what is in use.
A new one is a class with ``keep`` and a name in :data:`POLICIES`.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Final, Literal, Protocol

from ballastd.autosettings import AutoSettings

__all__ = [
    "POLICIES",
    "IdleOverrides",
    "IdleRules",
    "IdleWorkload",
    "NeverOffer",
    "OptimisePolicy",
    "PolicyName",
    "RecentUse",
]

_NS: Final = 1_000_000_000


@dataclass(frozen=True, slots=True)
class IdleRules:
    """What counts for one workload now."""

    idle_after_s: float
    reclaim: bool = True
    evictable: bool = True
    recent_uses: int = 3
    recent_within_s: float = 3600.0


@dataclass(frozen=True, slots=True)
class IdleOverrides:
    """What the policy of one workload says. ``None`` follows the setting of Auto Optimise."""

    idle_after_s: float | None = None
    reclaim: bool = True
    evictable: bool = True
    recent_uses: int | None = None
    recent_within_s: float | None = None

    def rules(self, settings: AutoSettings) -> IdleRules:
        after, uses, within = self.idle_after_s, self.recent_uses, self.recent_within_s
        return IdleRules(
            idle_after_s=settings.idle_after_s if after is None else after,
            reclaim=self.reclaim,
            evictable=self.evictable,
            recent_uses=settings.recent_uses if uses is None else uses,
            recent_within_s=settings.recent_within_s if within is None else within,
        )


@dataclass(frozen=True, slots=True)
class IdleWorkload:
    """What a policy may know."""

    spec_name: str
    rules: IdleRules
    now_ns: int
    idle_since_ns: int
    uses_ns: tuple[int, ...]
    """When each separate use ended, oldest first, as far as it was seen."""


class OptimisePolicy(Protocol):
    def keep(self, workload: IdleWorkload) -> str | None:
        """Why it is not offered although it is idle; ``None`` offers it."""


class RecentUse:
    """The default. What was used several times lately is probably needed again soon, and
    loading a model again costs more than its memory is worth until then."""

    def keep(self, workload: IdleWorkload) -> str | None:
        rules = workload.rules
        start = workload.now_ns - round(rules.recent_within_s * _NS)
        uses = sum(at >= start for at in workload.uses_ns)
        if not rules.recent_uses or uses < rules.recent_uses:
            return None
        times = "once" if uses == 1 else f"{uses} times"
        return f"recently active: used {times} in the last {_span(rules.recent_within_s)}"


class NeverOffer:
    """Optimise is off."""

    def keep(self, workload: IdleWorkload) -> str | None:
        return 'Optimise is off (optimise_policy = "off")'


PolicyName = Literal["recent-use", "off"]

POLICIES: Final[Mapping[PolicyName, OptimisePolicy]] = {
    "recent-use": RecentUse(),
    "off": NeverOffer(),
}


def _span(seconds: float) -> str:
    return f"{seconds / 60:.0f} min" if seconds % 60 == 0 else f"{seconds:g} s"
