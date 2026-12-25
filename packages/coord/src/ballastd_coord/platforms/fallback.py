"""Any other system: ``nice``, which every one has."""

from __future__ import annotations

from collections.abc import Sequence

from ballastd_coord.config import Config
from ballastd_coord.platforms.base import AS_IT_IS, Limiter, Memory, linux_memory, very_nice

__all__ = ["FallbackNice"]


class FallbackNice:
    name = "fallback-nice"
    limits = ""

    def gives(self, kind: str, config: Config) -> str:
        del config
        return "nice 19" if kind == "batch" else "normal priority"

    def prefix(self, weight: int, cpus: float | None) -> list[str]:
        del weight
        if cpus is not None:
            raise OSError("--cpus needs macOS, or Linux with a systemd user session")
        return []

    def adopt(self, weight: int, cpus: float | None) -> bool:
        del weight
        return cpus is None

    def treatment(self, kind: str, config: Config) -> str:
        del config
        return "nice" if kind == "batch" else AS_IT_IS

    def become(self, treatment: str, command: Sequence[str]) -> list[str]:
        if treatment != AS_IT_IS:
            very_nice()
        return list(command)

    def limiter(self, cpus: float) -> Limiter | None:
        del cpus
        return None

    def memory(self) -> Memory:
        return linux_memory()
