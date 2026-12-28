"""Release verification: is every process of a workload really gone?

A workload's memory is released only when *all* of these agree:

* the driver says the main process instance is not alive;
* the driver says the workload's cgroup is drained (no orphaned children);
* the cgroup probe classifies the scope as
  :attr:`~ballastd.probes.protocol.ScopeState.RELEASED` (no process and no
  user pages left; a kernel-only residual is allowed) or
  :attr:`~ballastd.probes.protocol.ScopeState.REMOVED` (directory confirmed
  absent). ``POPULATED``, ``PINNED`` and every probe failure fail closed.

The engine additionally requires a fresh probe sweep to attribute zero usage
to the workload before it credits the memory back to the ledger, so neither
an orphaned worker child nor a stale observation can fake a release.
"""

from __future__ import annotations

from dataclasses import dataclass

from ballastd.drivers.protocol import Driver
from ballastd.errors import BallastError
from ballastd.lease import ProcessIdentity
from ballastd.probes.protocol import BreachReporter, CgroupProbe, ScopeState

__all__ = ["ReleaseCheck", "ReleaseVerifier"]


@dataclass(frozen=True, slots=True)
class ReleaseCheck:
    alive: bool | None
    """Main process alive per the driver (``None``: driver could not tell)."""
    drained: bool | None
    """Cgroup drained per the driver (``None``: the driver could not tell)."""
    scope: ScopeState | None
    """What the scope still holds per the probe (``None``: probe failed)."""

    @property
    def verified(self) -> bool:
        """Every source positively agrees; any unknown answer fails closed."""
        return (
            self.alive is False
            and self.drained is True
            and self.scope is not None
            and self.scope.released
        )


class ReleaseVerifier:
    def __init__(self, driver: Driver, cgroups: CgroupProbe) -> None:
        self._driver = driver
        self._cgroups = cgroups

    def breached_scopes(self) -> frozenset[str]:
        """Scopes that a process escaped from. Never waits."""
        probe = self._cgroups
        return probe.breached_scopes() if isinstance(probe, BreachReporter) else frozenset()

    def check(self, process: ProcessIdentity) -> ReleaseCheck:
        """Synchronous; call off the event loop."""
        try:
            alive: bool | None = self._driver.is_alive(process)
        except (BallastError, OSError):
            alive = None
        try:
            drained: bool | None = self._driver.is_drained(process)
        except (BallastError, OSError):
            drained = None
        try:
            scope: ScopeState | None = self._cgroups.scope_state(process.cgroup_path)
        except (BallastError, OSError):
            scope = None
        return ReleaseCheck(alive, drained, scope)
