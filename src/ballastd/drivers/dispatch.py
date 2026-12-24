"""Mixed native and container workloads under one ``process``-driver daemon.

Launch dispatches on :attr:`~ballastd.workload.LaunchSpec.driver`. Every later
operation dispatches on the :class:`~ballastd.lease.ProcessIdentity` alone, so
it works the same after a daemon restart as in the process that launched it:

* a scope directly under the native driver's parent is a native workload
  (:class:`~ballastd.drivers.process.ProcessDriver` in a cgroup, or
  :class:`~ballastd.drivers.macos_process.MacosProcessDriver` in a process group);
* any other scope must be a docker container cgroup
  (``.../docker-<id>.scope`` or ``.../docker/<id>``) whose container carries
  the ``ballastd.workload_id`` label; its container id comes from the path.
  Containers this instance launched are remembered by identity.

Anything else is foreign and fails closed.

The runtime always uses this driver in ``process`` mode, so a container keeps
being managed after its profile is removed from the configuration. Native
workloads never invoke the ``docker`` CLI: it runs only to launch a docker
workload, to handle a container cgroup, or to reclaim a launch whose kind
this instance never saw (after a restart), and then only if the CLI is
installed. Without it, ballastd could never have created a container.

On macOS containers run in a virtual machine, where the host can neither measure
them nor verify their release. There is no container driver there (``docker`` is
``None``), and a docker workload is refused before anything starts.
"""

from __future__ import annotations

import shutil
import threading
from collections.abc import Callable
from typing import Protocol

from ballastd.drivers.docker import DockerDriver, container_id_of, container_name
from ballastd.drivers.protocol import Driver, ExitStatus, Finalizer, ScopeOwner
from ballastd.errors import DriverError, LaunchRejected
from ballastd.lease import ProcessIdentity
from ballastd.workload import LaunchSpec, WorkloadDriver

__all__ = ["DispatchDriver", "NativeDriver"]


class NativeDriver(Driver, Finalizer, ScopeOwner, Protocol):
    """What launches native workloads: every scope it makes is directly under ``parent``."""

    @property
    def parent(self) -> str: ...

    def stop(self, process: ProcessIdentity, grace: float = 5) -> None: ...


class DispatchDriver:
    def __init__(
        self,
        process: NativeDriver,
        docker: Callable[[str], DockerDriver] | None,
        *,
        docker_installed: Callable[[], bool] = lambda: shutil.which("docker") is not None,
    ) -> None:
        """``docker(ref)`` builds a driver for one container, by name or full id.

        ``None``: this host cannot manage containers.
        """
        self.process = process
        self._docker = docker
        self._docker_installed = docker_installed
        self._kinds: dict[str, WorkloadDriver] = {}
        self._containers: dict[ProcessIdentity, DockerDriver] = {}
        self._reclaimers: dict[str, DockerDriver] = {}
        self._lock = threading.Lock()

    def scope_for(self, workload_id: str) -> str:
        return self.process.scope_for(workload_id)

    def launch(self, workload_id: str, spec: LaunchSpec) -> ProcessIdentity:
        with self._lock:
            self._kinds[workload_id] = spec.driver
        if spec.driver == "process":
            return self.process.launch(workload_id, spec)
        if self._docker is None:
            raise LaunchRejected("docker workloads need a Linux host (cgroup v2)")
        identity = self._docker(container_name(workload_id)).launch(workload_id, spec)
        container_id = container_id_of(identity.cgroup_path)
        if container_id is None:  # pragma: no cover - DockerDriver.launch verified it
            raise DriverError(f"unexpected container scope {identity.cgroup_path}")
        with self._lock:
            # Names can be reassigned (rename, remove + recreate); ids cannot.
            self._containers[identity] = self._docker(container_id)
        return identity

    def _container(self, process: ProcessIdentity) -> DockerDriver | None:
        """The container driver for ``process``, or ``None`` for a native scope."""
        if process.cgroup_path.rpartition("/")[0] == self.process.parent:
            return None
        with self._lock:
            known = self._containers.get(process)
        if known is not None:
            return known
        container_id = container_id_of(process.cgroup_path)
        if container_id is None or self._docker is None:
            raise DriverError(f"foreign scope {process.cgroup_path}")
        container = self._docker(container_id)
        info = container.info()
        if info is not None and info.workload_id is None:
            raise DriverError(f"container {container_id[:12]} is not managed by ballastd")
        with self._lock:
            return self._containers.setdefault(process, container)

    def _target(self, process: ProcessIdentity) -> NativeDriver | DockerDriver:
        return self._container(process) or self.process

    def request_stop(self, process: ProcessIdentity) -> None:
        self._target(process).request_stop(process)

    def kill(self, process: ProcessIdentity) -> None:
        self._target(process).kill(process)

    def stop(self, process: ProcessIdentity, grace: float = 5) -> None:
        self._target(process).stop(process, grace)

    def is_alive(self, process: ProcessIdentity) -> bool:
        return self._target(process).is_alive(process)

    def is_drained(self, process: ProcessIdentity) -> bool:
        return self._target(process).is_drained(process)

    def exit_status(self, process: ProcessIdentity) -> ExitStatus | None:
        return self._target(process).exit_status(process)

    def output(self, process: ProcessIdentity) -> str | None:
        container = self._container(process)
        return None if container is None else container.output(process)

    def finalize(self, process: ProcessIdentity) -> None:
        self._target(process).finalize(process)
        with self._lock:
            self._containers.pop(process, None)

    def reclaim_scope(self, workload_id: str) -> bool:
        """Reclaim the native scope and the container a launch may have left behind."""
        with self._lock:
            kind = self._kinds.get(workload_id)
        released = True
        if kind != "docker":
            released = self.process.reclaim_scope(workload_id)
        if self._docker is None:
            return released
        if kind == "docker" or (kind is None and self._docker_installed()):
            with self._lock:
                container = self._reclaimers.get(workload_id)
                if container is None:
                    # One driver per workload across polls: it remembers the cgroup.
                    container = self._docker(container_name(workload_id))
                    self._reclaimers[workload_id] = container
            if container.reclaim_scope(workload_id):
                with self._lock:
                    self._reclaimers.pop(workload_id, None)
            else:
                released = False
        return released
