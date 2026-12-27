"""Delegated cgroup v2 subtrees for the ``process`` driver (``cgroup_parent = "auto"``).

A systemd unit with ``Delegate=yes`` hands its own cgroup to the daemon. The
generated unit (``ballast service install``) also sets
``DelegateSubgroup=supervisor``, so systemd starts the daemon in a leaf::

    <service cgroup>/                 delegated base (owned by the daemon's user)
    <service cgroup>/supervisor/      the daemon process itself
    <service cgroup>/workloads/       resolved cgroup_parent
    <service cgroup>/workloads/<id>/  one scope per workload

The leaf matters: cgroup v2's no-internal-processes rule forbids enabling the
memory controller for children of a cgroup that still has member processes.
``DelegateSubgroup=`` needs systemd >= 254. On older systemd it is ignored and
the daemon moves itself into ``supervisor`` at startup, but only when a strict
read of ``cgroup.procs`` shows it is the sole member of its cgroup.

Everything here except :func:`prepare_delegated_subtree` is read-only.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from ballastd import hostos
from ballastd.config import DaemonConfig, DriverKind
from ballastd.errors import ConfigError
from ballastd.lease import validate_cgroup_path

__all__ = [
    "AUTO_CGROUP_PARENT",
    "SERVICE_UNIT",
    "SUPERVISOR_LEAF",
    "WORKLOADS_LEAF",
    "AutoDelegation",
    "delegation_base",
    "parse_proc_cgroup",
    "prepare_delegated_subtree",
    "read_members",
    "read_self_cgroup",
    "resolve_auto",
    "resolve_config_cgroups",
    "service_cgroup",
    "user_delegation_available",
    "user_manager_cgroup",
    "workloads_problem",
]

AUTO_CGROUP_PARENT = "auto"
SERVICE_UNIT = "ballastd.service"
SUPERVISOR_LEAF = "supervisor"
WORKLOADS_LEAF = "workloads"


def parse_proc_cgroup(text: str) -> str:
    """The cgroup v2 path from ``/proc/<pid>/cgroup`` content (the ``0::`` row)."""
    rows = [line[3:] for line in text.splitlines() if line.startswith("0::")]
    if len(rows) != 1 or not rows[0].startswith("/"):
        raise ConfigError("no unique cgroup v2 entry in /proc/self/cgroup")
    return rows[0]


def read_self_cgroup(proc_root: Path = Path("/proc")) -> str:
    try:
        return parse_proc_cgroup((proc_root / "self/cgroup").read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError) as exc:
        raise ConfigError(f"cannot read {proc_root}/self/cgroup: {exc}") from exc


def delegation_base(self_cgroup: str) -> str:
    """The delegated base: the parent of a ``supervisor`` leaf, else the cgroup itself."""
    head, _, leaf = self_cgroup.rpartition("/")
    return head if leaf == SUPERVISOR_LEAF and head else self_cgroup


def user_manager_cgroup(uid: int) -> str:
    return f"/user.slice/user-{uid}.slice/user@{uid}.service"


def service_cgroup(uid: int) -> str:
    """Where systemd places the generated ``ballastd.service`` for ``uid``."""
    if uid == 0:
        return f"/system.slice/{SERVICE_UNIT}"
    return f"{user_manager_cgroup(uid)}/app.slice/{SERVICE_UNIT}"


def _words(path: Path) -> list[str]:
    try:
        return path.read_text(encoding="utf-8").split()
    except (OSError, UnicodeDecodeError):
        return []


def _dir(cgroup_root: Path, group: str) -> Path:
    return cgroup_root / validate_cgroup_path(group).lstrip("/")


def _writable(directory: Path) -> bool:
    return directory.is_dir() and os.access(directory, os.W_OK | os.X_OK)


def read_members(procs: Path) -> set[int]:
    """PIDs in a ``cgroup.procs`` file; :class:`ConfigError` if unreadable or malformed."""
    try:
        words = procs.read_text(encoding="ascii").split()
    except (OSError, UnicodeDecodeError) as exc:
        raise ConfigError(f"cannot read {procs}: {exc}") from exc
    if not all(w.isdigit() and int(w) > 0 for w in words):
        raise ConfigError(f"malformed {procs}")
    return {int(w) for w in words}


def user_delegation_available(cgroup_root: Path, uid: int) -> bool:
    """Would a generated service unit for ``uid`` get a memory-capable delegated cgroup?

    For a regular user the systemd user manager's slice must also be writable
    by that user (systemd chowns the delegated manager cgroup to its user).
    """
    slice_group = service_cgroup(uid).rpartition("/")[0]
    manager = cgroup_root / user_manager_cgroup(uid).lstrip("/")
    if uid != 0 and not manager.is_dir():
        return False
    directory = _dir(cgroup_root, slice_group)
    if uid != 0 and not directory.is_dir():
        # app.slice appears with the first app; the manager must offer memory then.
        directory = manager
    if not directory.is_dir() or (uid != 0 and not _writable(directory)):
        return False
    return "memory" in _words(directory / "cgroup.controllers")


def workloads_problem(cgroup_root: Path, base: str) -> str | None:  # noqa: PLR0911
    """Why ``<base>/workloads`` cannot hold memory-accounted scopes, or ``None`` if it can.

    Read-only. If the child does not exist yet, the base must be writable and
    able to enable memory for it (no member processes of its own).
    """
    base_dir = _dir(cgroup_root, base)
    workloads = base_dir / WORKLOADS_LEAF
    shown = f"{base}/{WORKLOADS_LEAF}"
    try:
        if workloads.is_dir():
            if not _writable(workloads):
                return f"{shown} is not writable by this user"
            if "memory" not in _words(workloads / "cgroup.controllers"):
                return f"the memory controller is not available in {shown}"
            if read_members(workloads / "cgroup.procs"):
                return f"{shown} has member processes (it must stay empty)"
            return None
        if not _writable(base_dir):
            return f"{base} is not writable by this user"
        if "memory" not in _words(base_dir / "cgroup.subtree_control") and read_members(
            base_dir / "cgroup.procs"
        ):
            return (
                f"{base} has member processes, so memory cannot be enabled for {shown} "
                "(the daemon must run in its supervisor leaf)"
            )
    except ConfigError as exc:
        return str(exc)
    return None


@dataclass(frozen=True, slots=True)
class AutoDelegation:
    """``cgroup_parent = "auto"`` resolved for the running daemon."""

    self_cgroup: str
    base: str
    parent: str
    migrate: bool
    """The daemon still shares ``base`` and must move into ``base/supervisor``."""

    @property
    def supervisor(self) -> str:
        return f"{self.base}/{SUPERVISOR_LEAF}"


def resolve_auto(
    cgroup_root: Path = Path("/sys/fs/cgroup"),
    proc_root: Path = Path("/proc"),
    *,
    pid: int | None = None,
) -> AutoDelegation:
    """Resolve ``auto`` from this process's own cgroup, or explain why it cannot be.

    Read-only. Raises :class:`~ballastd.errors.ConfigError` unless the base is a
    writable, memory-capable cgroup the daemon may own: either it already runs
    in a ``supervisor`` leaf, or it is the base's only member.
    """
    pid = os.getpid() if pid is None else pid
    hint = (
        "cgroup_parent = 'auto' needs a delegated cgroup owned by the daemon; run it with "
        "`ballast service install` (systemd Delegate=yes) or set an explicit cgroup_parent"
    )
    own = read_self_cgroup(proc_root)
    base = delegation_base(own)
    try:
        directory = _dir(cgroup_root, base)
    except ValueError as exc:
        raise ConfigError(f"the daemon runs in the root cgroup ({own}); {hint}") from exc
    if not directory.is_dir() or not os.access(directory, os.W_OK | os.X_OK):
        raise ConfigError(f"{base} is not writable by this user; {hint}")
    if "memory" not in _words(directory / "cgroup.controllers"):
        raise ConfigError(f"the memory controller is not delegated to {base}; {hint}")
    migrate = base == own
    if migrate:
        members = read_members(directory / "cgroup.procs")
        if members != {pid}:
            raise ConfigError(
                f"{base} does not contain exactly this daemon ({len(members)} member(s)); {hint}"
            )
    return AutoDelegation(
        self_cgroup=own, base=base, parent=f"{base}/{WORKLOADS_LEAF}", migrate=migrate
    )


def prepare_delegated_subtree(
    resolved: AutoDelegation,
    cgroup_root: Path = Path("/sys/fs/cgroup"),
    *,
    pid: int | None = None,
) -> None:
    """Move the daemon into ``supervisor`` (if needed) and ready ``workloads``.

    Enables memory for the base's children, creates ``<base>/workloads``,
    verifies it is writable, memory-capable and empty, and enables memory for
    its children (the workload scopes). Idempotent. Writes only inside the
    delegated base; raises :class:`~ballastd.errors.ConfigError` on any doubt.
    """
    pid = os.getpid() if pid is None else pid
    base = _dir(cgroup_root, resolved.base)
    supervisor = _dir(cgroup_root, resolved.supervisor)
    workloads = _dir(cgroup_root, resolved.parent)
    try:
        if resolved.migrate:
            supervisor.mkdir(exist_ok=True)
            (supervisor / "cgroup.procs").write_text(f"{pid}\n", encoding="ascii")
        control = base / "cgroup.subtree_control"
        if "memory" not in _words(control):
            control.write_text("+memory", encoding="ascii")
        workloads.mkdir(exist_ok=True)
    except OSError as exc:
        raise ConfigError(f"cannot prepare delegated cgroup {resolved.base}: {exc}") from exc
    problem = workloads_problem(cgroup_root, resolved.base)
    if problem is not None:
        raise ConfigError(f"delegated cgroup not usable: {problem}")
    try:
        control = workloads / "cgroup.subtree_control"
        if "memory" not in _words(control):
            control.write_text("+memory", encoding="ascii")
    except OSError as exc:
        raise ConfigError(f"cannot enable memory accounting in {resolved.parent}: {exc}") from exc


def resolve_config_cgroups(
    config: DaemonConfig,
    driver: DriverKind,
    cgroup_root: Path = Path("/sys/fs/cgroup"),
    proc_root: Path = Path("/proc"),
    *,
    pid: int | None = None,
) -> DaemonConfig:
    """Return ``config`` with ``cgroup_parent = "auto"`` resolved and prepared.

    Only the ``process`` driver uses cgroups; other drivers get ``config`` back
    unchanged, and so does macOS, whose ``process`` driver contains workloads in
    process groups. Raises :class:`~ballastd.errors.ConfigError` when ``auto`` cannot
    be resolved, so the daemon refuses to start instead of failing every launch.
    On Windows scopes are job objects, which need no delegation: any name will do.
    """
    if (
        hostos.is_macos()
        or driver != "process"
        or config.daemon.cgroup_parent != AUTO_CGROUP_PARENT
    ):
        return config
    if hostos.is_windows():
        parent = f"/{WORKLOADS_LEAF}"
    else:
        resolved = resolve_auto(cgroup_root, proc_root, pid=pid)
        prepare_delegated_subtree(resolved, cgroup_root, pid=pid)
        parent = resolved.parent
    given = config.model_dump(exclude_unset=True)
    daemon = {**given.get("daemon", {}), "cgroup_parent": parent}
    return DaemonConfig.model_validate({**given, "daemon": daemon})
