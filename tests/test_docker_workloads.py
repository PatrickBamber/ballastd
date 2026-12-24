"""Per-workload docker containers under the ``process`` driver.

A simulated docker CLI (:class:`DockerHost`) runs containers whose init
processes live in the container runtime's own cgroup
(``/system.slice/docker-<id>.scope``), never in the daemon's delegated subtree.
It doubles as the cgroup probe, keyed by cgroup *path*, so these tests prove
the sweep reads a container's memory from the container's cgroup.
"""

from __future__ import annotations

import asyncio
import json
import subprocess
import sys
from collections.abc import Iterator, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, cast
from unittest.mock import Mock

import pytest
from pydantic import ValidationError

from ballastd.api.runtime import DaemonRuntime, ServerSettings, build_components
from ballastd.api.schemas import ProfileView
from ballastd.config import DaemonConfig, load_config
from ballastd.drivers import DispatchDriver, DockerDriver, Driver, Finalizer, ProcessDriver
from ballastd.drivers.docker import WORKLOAD_LABEL, container_id_of, container_name
from ballastd.drivers.protocol import ScopeOwner
from ballastd.errors import DriverError, LaunchRejected, ScopeGone
from ballastd.lease import ProcessIdentity
from ballastd.ledger import ChargeLedger
from ballastd.lifecycle import WorkloadState
from ballastd.orchestrator import Orchestrator, ProbeSweepSource, RecoveryBlocked
from ballastd.orchestrator.verify import ReleaseVerifier
from ballastd.probes import CgroupV2Probe
from ballastd.probes.fake import FakeProbe
from ballastd.probes.protocol import MemInfo, ScopeState, WorkloadUsage
from ballastd.store import StateStore
from ballastd.topology import Topology
from ballastd.workload import LaunchSpec, WorkloadSpec, validate_docker_args
from tests.test_orchestrator_harness import (
    BOOT,
    FAST,
    GIB,
    UMA,
    ManualClock,
    SimHost,
    make_orchestrator,
    make_store,
)

linux_only = pytest.mark.skipif(not sys.platform.startswith("linux"), reason="process driver")

GPU_ARGS = (
    "--gpus",
    "all",
    "--ipc=host",
    "-p",
    "0.0.0.0:8000:8000",
    "-v",
    "/srv/models:/models:ro",
    "--entrypoint",
    "vllm",
    "-it",
    "--shm-size=16g",
    "-e",
    "HF_HUB_OFFLINE=1",
    "--label",
    "team.role=inference",
    "--detach-keys=ctrl-x",
)


def docker_spec(
    name: str, charge: int, docker_args: Sequence[str] = GPU_ARGS, **extra: Any
) -> WorkloadSpec:
    return WorkloadSpec.model_validate(
        {
            "name": name,
            "driver": "docker",
            "launch": {
                "argv": ["vllm/vllm-openai:latest", "serve", "/models/m"],
                "docker_args": list(docker_args),
                "env": {"HF_HOME": "/models"},
            },
            "charges": {"host": charge},
            "startup_timeout_s": 0.05,
            "stop_grace_s": 0.02,
            **extra,
        }
    )


# -- configuration ------------------------------------------------------------------------


def test_driver_defaults_to_process_and_reaches_the_launch_spec() -> None:
    native = WorkloadSpec.model_validate(
        {"name": "n", "launch": {"argv": ["/bin/true"]}, "charges": {"host": 1}}
    )
    assert native.driver == native.launch.driver == "process"
    assert native.launch.docker_args == ()
    docker = docker_spec("vllm", GIB)
    assert docker.driver == docker.launch.driver == "docker"
    assert docker.launch.docker_args == GPU_ARGS
    # A constructed LaunchSpec inherits the workload's driver too.
    built = WorkloadSpec(
        name="b",
        driver="docker",
        launch=LaunchSpec(argv=("img",)),
        charges={"host": 1},
    )
    assert built.launch.driver == "docker"
    # Round trip (load_config re-validates a dump).
    assert WorkloadSpec.model_validate(docker.model_dump()) == docker


def test_docker_args_require_the_docker_driver() -> None:
    with pytest.raises(ValidationError, match="requires driver"):
        WorkloadSpec.model_validate(
            {
                "name": "n",
                "launch": {"argv": ["/bin/true"], "docker_args": ["--gpus", "all"]},
                "charges": {"host": 1},
            }
        )
    with pytest.raises(ValidationError, match="requires driver"):
        LaunchSpec(argv=("x",), docker_args=("--gpus", "all"))
    with pytest.raises(ValidationError, match="must match"):
        WorkloadSpec.model_validate(
            {
                "name": "n",
                "driver": "process",
                "launch": {"argv": ["img"], "driver": "docker"},
                "charges": {"host": 1},
            }
        )
    with pytest.raises(ValidationError):
        WorkloadSpec.model_validate(
            {"name": "n", "driver": "podman", "launch": {"argv": ["i"]}, "charges": {"host": 1}}
        )


@pytest.mark.parametrize(
    "bad",
    [
        ("--name", "x"),
        ("--name=x",),
        ("-d",),
        ("-itd",),
        ("--detach",),
        ("--detach=false",),
        ("--rm",),
        ("--rm=true",),
        ("--restart", "always"),
        ("--restart=unless-stopped",),
        ("--label", "ballastd.workload_id=other"),
        ("--label=ballastd.x=1",),
        ("-l", "ballastd.x"),
        ("-lballastd.x",),
        ("-l=ballastd.x",),
        ("-il", "ballastd.x"),
        ("--label-file", "/etc/labels"),
        ("--cgroup-parent=/ballast",),
        ("--label",),
        ("--",),
        ("a\x00b",),
        # Regressions: an inline ``=`` consumes the label value, even when empty ...
        ("-l=", "--rm"),
        ("-il=", "--rm"),
        ("-l=", "-d"),
        # ... and a value-taking flag can never hide a forbidden flag after it.
        ("-h", "-l", "--rm"),
        ("--entrypoint", "--label", "--rm"),
        ("-l", "--name=x"),
        ("--label", "-d"),
        ("-l", "-itd"),
        "--gpus all",
    ],
)
def test_docker_args_reject_owned_flags(bad: object) -> None:
    with pytest.raises(ValidationError):
        LaunchSpec.model_validate({"argv": ["img"], "driver": "docker", "docker_args": bad})


def test_inline_empty_label_value_consumes_nothing() -> None:
    assert validate_docker_args(("-l=", "--gpus", "all")) == ("-l=", "--gpus", "all")
    assert validate_docker_args(("-il=", "-p", "1:1")) == ("-il=", "-p", "1:1")


def test_docker_args_accept_gpu_port_volume_flags() -> None:
    assert validate_docker_args(GPU_ARGS) == GPU_ARGS
    # Values of value-taking short flags are not flags.
    assert validate_docker_args(("-eMODE=d", "-p8000:8000", "-l", "app=x"))


def test_toml_config_with_mixed_workloads(tmp_path: Path) -> None:
    path = tmp_path / "ballastd.toml"
    path.write_text(
        """
state_dir = "state"

[topology]
[[topology.pools]]
id = "unified"
kind = "unified"
capacity_bytes = "64GiB"
floor_bytes = "4GiB"

[[topology.domains]]
id = "host"
kind = "host"
pool = "unified"

[[workloads]]
name = "native"
charges = { host = "4GiB" }
[workloads.launch]
argv = ["/usr/bin/llama-server", "-m", "/models/a.gguf"]

[[workloads]]
name = "vllm"
driver = "docker"
charges = { host = "38GiB" }
[workloads.launch]
argv = ["vllm/vllm-openai:latest", "serve", "/models/m"]
docker_args = ["--gpus", "all", "--ipc=host", "-p", "127.0.0.1:8000:8000"]
"""
    )
    cfg = load_config(path)
    native, vllm = cfg.workloads
    assert (native.driver, vllm.driver) == ("process", "docker")
    assert vllm.launch.docker_args[:2] == ("--gpus", "all")
    with pytest.raises(ValidationError):
        DaemonConfig.model_validate(
            {
                **cfg.model_dump(),
                "workloads": [{**vllm.model_dump(), "driver": "process"}],
            }
        )


def test_profile_view_exposes_driver() -> None:
    view = {
        "name": "p",
        "charges": {"host": 1},
        "argv": ["x"],
        "startup_timeout_s": 1.0,
        "stop_grace_s": 1.0,
        "ttl_s": None,
        "idle_ttl_s": None,
        "priority": 0,
        "evictable": True,
    }
    assert ProfileView.model_validate(view).driver == "process"
    assert ProfileView.model_validate({**view, "driver": "docker"}).driver == "docker"
    with pytest.raises(ValidationError):
        ProfileView.model_validate({**view, "driver": "systemd"})


# -- simulated docker host -----------------------------------------------------------------


@dataclass
class Container:
    id: str
    name: str
    pid: int
    labels: dict[str, str]
    argv: list[str]
    status: str = "running"
    exit_code: int = 0
    stop_signal: str = ""
    ignores_signal: bool = False
    """Ignore the graceful stop signal (only ``docker kill`` ends it)."""
    auto_remove: bool = False
    restart: str = "no"


@dataclass
class DockerHost(FakeProbe):
    """A docker CLI + cgroup v2 probe simulation; usage is keyed by cgroup path."""

    usage_by_name: dict[str, int] = field(default_factory=dict)
    """Memory a container named so occupies while running."""
    containers: dict[str, Container] = field(default_factory=dict)
    calls: list[list[str]] = field(default_factory=list)
    path_usage: dict[str, int] = field(default_factory=dict)
    pinned: set[str] = field(default_factory=set)
    rm_fails: bool = False
    port_taken: bool = False
    capacity: int = 64 * GIB
    _next: int = 4000

    def __post_init__(self) -> None:
        self.refresh()

    # memory model
    def refresh(self) -> None:
        free = self.capacity - sum(self.path_usage.values())
        self.meminfo = MemInfo(
            mem_total=self.capacity, mem_available=free, swap_total=0, swap_free=0
        )

    @staticmethod
    def scope(container: Container) -> str:
        return f"/system.slice/docker-{container.id}.scope"

    def _find(self, ref: str) -> Container | None:
        for c in self.containers.values():
            if ref in (c.id, c.name):
                return c
        return None

    def _exit(self, c: Container, code: int) -> None:
        c.status, c.exit_code = "exited", code
        self.pid_groups.pop(c.pid, None)
        c.pid = 0
        scope = self.scope(c)
        self.populated.pop(scope, None)
        self.path_usage.pop(scope, None)
        if scope in self.pinned:
            self.scope_states[scope] = ScopeState.PINNED
        self.refresh()

    # docker CLI
    def __call__(self, argv: list[str], **_: Any) -> subprocess.CompletedProcess[str]:
        self.calls.append(argv)
        assert argv[0] == "docker"
        cmd, args = argv[1], argv[2:]
        if cmd == "run":
            code, out, err = self._run(args)
        else:
            c = self._find(args[-1])
            if c is None:
                code, out, err = 1, "", f"Error: No such object: {args[-1]}"
            else:
                code, out, err = getattr(self, f"_{cmd}")(c, args)
        return subprocess.CompletedProcess(argv, code, out, err)

    def _run(self, args: list[str]) -> tuple[int, str, str]:
        # Like docker's flag parser: options stop at ``--``, and the last one wins.
        opts = args[: args.index("--")]
        name = [opts[i + 1] for i, a in enumerate(opts) if a == "--name"][-1]
        if name in self.containers:
            return (
                125,
                "",
                (
                    f'docker: Error response from daemon: Conflict. The container name "/{name}" '
                    'is already in use by container "0123". You have to remove (or rename) it.'
                ),
            )
        labels = dict(opts[i + 1].split("=", 1) for i, a in enumerate(opts) if a == "--label")
        self._next += 1
        c = Container(f"{self._next:064x}", name, self._next, labels, args)
        c.auto_remove = "--rm" in opts
        c.restart = next((a.split("=", 1)[1] for a in opts if a.startswith("--restart=")), "no")
        self.containers[name] = c
        if self.port_taken:
            c.status, c.pid = "created", 0  # created, but starting it failed
            return (
                125,
                "",
                "Error starting userland proxy: listen tcp4 0.0.0.0:8000: bind: "
                + ("address already in use"),
            )
        scope = self.scope(c)
        self.pid_groups[c.pid] = scope
        self.populated[scope] = True
        self.scope_states.pop(scope, None)
        self.path_usage[scope] = self.usage_by_name.get(name, 0)
        self.refresh()
        return 0, c.id + "\n", ""

    def _inspect(self, c: Container, args: list[str]) -> tuple[int, str, str]:
        if args[args.index("--format") + 1] == "{{json .State}}":
            out: dict[str, Any] = {
                "Pid": c.pid,
                "Status": c.status,
                "ExitCode": c.exit_code,
                "OOMKilled": False,
            }
        else:
            out = {
                "id": c.id,
                "name": "/" + c.name,
                "labels": c.labels or None,
                "stop_signal": c.stop_signal or None,  # docker omits an unset one
                "auto_remove": c.auto_remove,
                "restart": {"Name": c.restart, "MaximumRetryCount": 0},
            }
        return 0, json.dumps(out), ""

    def _kill(self, c: Container, args: list[str]) -> tuple[int, str, str]:
        if c.status != "running":
            return 1, "", "is not running"
        graceful = any(a.startswith("--signal=") for a in args)
        if not (graceful and c.ignores_signal):
            self._exit(c, 143 if graceful else 137)
        return 0, "", ""

    def _stop(self, c: Container, args: list[str]) -> tuple[int, str, str]:
        if c.status == "running":
            self._exit(c, 137 if c.ignores_signal else 143)
        return 0, "", ""

    def _logs(self, _: Container, args: list[str]) -> tuple[int, str, str]:
        assert args[:-1] == ["--tail", "400"]
        return 0, "out\n", "err\n"

    def _rm(self, c: Container, args: list[str]) -> tuple[int, str, str]:
        if self.rm_fails or (c.status == "running" and "--force" not in args):
            return 1, "", "cannot remove"
        if c.status == "running":
            self._exit(c, 137)
        del self.containers[c.name]
        scope = self.scope(c)
        if self.scope_states.get(scope) is not ScopeState.PINNED:
            self.scope_states[scope] = ScopeState.REMOVED
        return 0, "", ""

    # cgroup probe (CgroupV2Probe surface used by the docker driver)
    def identity(self, pid: int) -> ProcessIdentity:
        group = self.pid_groups[pid]
        return ProcessIdentity(boot_id=BOOT, pid=pid, start_time_ticks=pid, cgroup_path=group)

    def is_alive(self, process: ProcessIdentity) -> bool:
        return self.pid_groups.get(process.pid) == process.cgroup_path

    def scope_removed(self, group: str) -> bool:
        return self.scope_state(group) is ScopeState.REMOVED

    def is_drained(self, cgroup_path: str) -> bool:
        return not self.is_populated(cgroup_path)

    def read_workload_usage(self, workload_id: str, cgroup_path: str) -> WorkloadUsage:
        if cgroup_path not in self.path_usage:
            raise ScopeGone(cgroup_path)
        return WorkloadUsage(
            workload_id=workload_id,
            cgroup_path=cgroup_path,
            usage={"host": self.path_usage[cgroup_path]},
            populated=self.is_populated(cgroup_path),
        )


@pytest.fixture
def host() -> DockerHost:
    return DockerHost()


def docker(host: DockerHost, ref: str) -> DockerDriver:
    return DockerDriver(ref, probe=cast(CgroupV2Probe, host), runner=host)


def native_mock() -> Mock:
    process = Mock(spec=ProcessDriver)
    process.parent = "/ballast"
    process.scope_for.side_effect = lambda wid: f"/ballast/{wid}"
    return process


def dispatch(
    host: DockerHost, process: Mock | None = None, *, installed: bool = True
) -> DispatchDriver:
    return DispatchDriver(
        cast(ProcessDriver, process or native_mock()),
        lambda ref: docker(host, ref),
        docker_installed=lambda: installed,
    )


# -- DockerDriver ----------------------------------------------------------------------------


def test_container_names_and_scope_ids() -> None:
    assert container_name("vllm-0123456789ab") == "ballastd-vllm-0123456789ab"
    # Injective over every valid workload id, although docker names forbid ``:``.
    names = {container_name(w) for w in ("a:b", "a_b", "a_.b", "a__b", "a:_b", "a_:b", "a::b")}
    assert len(names) == 7
    assert container_name("a:b") == "ballastd-a_.b"
    with pytest.raises(DriverError):
        container_name("a@b")  # a valid driver target, but not a docker name
    cid = "ab" * 32
    assert container_id_of(f"/system.slice/docker-{cid}.scope") == cid
    assert container_id_of(f"/docker/{cid}") == cid
    assert container_id_of(f"/user.slice/user-1000.slice/docker-{cid}.scope") == cid
    for other in ("/ballast/job", f"/ballast/{cid}", "/system.slice/docker.service", "/"):
        assert container_id_of(other) is None


def test_docker_launch_with_args_and_identity(host: DockerHost) -> None:
    spec = docker_spec("vllm", GIB).launch.model_copy(update={"cwd": "/work"})
    d = docker(host, container_name("vllm-1"))
    assert isinstance(d, Driver)
    assert isinstance(d, Finalizer)
    process = d.launch("vllm-1", spec)
    run = host.calls[0]
    assert run[:7] == [
        "docker",
        "run",
        "--detach",
        "--name",
        "ballastd-vllm-1",
        "--label",
        f"{WORKLOAD_LABEL}=vllm-1",
    ]
    tail = ["--env", "HF_HOME=/models", "--workdir", "/work", *GPU_ARGS, "--", *spec.argv]
    assert run[7:] == tail
    container = host.containers["ballastd-vllm-1"]
    # The identity names the container's own cgroup, outside the delegated parent.
    assert process.cgroup_path == f"/system.slice/docker-{container.id}.scope"
    assert process.pid == container.pid
    assert d.is_alive(process)
    assert not d.is_drained(process)
    assert d.exit_status(process) is None


def test_docker_launch_refuses_a_foreign_name_and_bad_args(host: DockerHost) -> None:
    d = docker(host, "ballastd-w")
    d.launch("w", docker_spec("w", GIB).launch)
    with pytest.raises(LaunchRejected, match="already in use"):
        docker(host, "ballastd-w").launch("w", docker_spec("w", GIB).launch)
    # Defence in depth: a spec built without validation still cannot pass owned flags.
    sneaky = LaunchSpec.model_construct(
        argv=("img",), env={}, cwd=None, driver="docker", docker_args=("--rm",)
    )
    with pytest.raises(LaunchRejected):
        docker(host, "ballastd-x").launch("x", sneaky)
    assert "ballastd-x" not in host.containers


@pytest.mark.parametrize(
    ("smuggled", "why"),
    [
        (("--name", "evil"), "name or label"),
        (("--label", f"{WORKLOAD_LABEL}=other"), "name or label"),
        (("--rm",), "removed or restarted"),
        (("--restart=always",), "removed or restarted"),
    ],
)
def test_launch_verifies_the_created_container(
    host: DockerHost, monkeypatch: pytest.MonkeyPatch, smuggled: tuple[str, ...], why: str
) -> None:
    """Defence in depth: even with the validator bypassed, a container docker
    created differently from what ballastd asked for is removed, never adopted."""
    monkeypatch.setattr("ballastd.drivers.docker.validate_docker_args", lambda args: args)
    spec = LaunchSpec.model_construct(
        argv=("img",), env={}, cwd=None, driver="docker", docker_args=smuggled
    )
    run_flags = ["--detach", "--name", "ballastd-w", "--label", f"{WORKLOAD_LABEL}=w"]
    with pytest.raises(DriverError, match=why):
        docker(host, "ballastd-w").launch("w", spec)
    # ballastd's own options precede docker_args, so they stay options.
    assert host.calls[0][2:7] == run_flags
    assert host.containers == {}


def test_port_conflict_is_not_a_name_conflict(host: DockerHost) -> None:
    """Regression: "address already in use" left a created container behind."""
    host.port_taken = True
    d = dispatch(host)
    with pytest.raises(DriverError) as caught:
        d.launch("vllm-1", docker_spec("vllm", GIB).launch)
    assert not isinstance(caught.value, LaunchRejected)
    assert host.containers["ballastd-vllm-1"].status == "created"
    assert d.reclaim_scope("vllm-1")  # what the engine does after a non-rejected failure
    assert "ballastd-vllm-1" not in host.containers


def test_docker_run_may_pull_for_longer(host: DockerHost) -> None:
    seen: list[float] = []

    def runner(argv: list[str], **kw: Any) -> subprocess.CompletedProcess[str]:
        seen.append(kw["timeout"])
        return host(argv)

    d = DockerDriver("ballastd-w", probe=cast(CgroupV2Probe, host), runner=runner, timeout=5)
    d.launch("w", docker_spec("w", GIB).launch)
    assert seen[0] == 900
    assert set(seen[1:]) == {5}
    with pytest.raises(DriverError):
        DockerDriver("x", launch_timeout=float("nan"))


@pytest.mark.parametrize(("grace", "seconds"), [(0.0, "1"), (0.2, "1"), (2.5, "3"), (30.0, "30")])
def test_docker_stop_grace_and_finalize(host: DockerHost, grace: float, seconds: str) -> None:
    d = docker(host, "ballastd-w")
    process = d.launch("w", docker_spec("w", GIB).launch)
    with pytest.raises(DriverError):
        d.finalize(process)  # still running: never removed
    d.stop(process, grace)
    assert host.calls[-1] == ["docker", "stop", "-t", seconds, "ballastd-w"]
    assert not d.is_alive(process)
    assert d.is_drained(process)
    assert d.output(process) == "out\nerr\n"
    d.finalize(process)
    assert host.calls[-1] == ["docker", "rm", "ballastd-w"]
    assert d.output(process) is None
    assert "ballastd-w" not in host.containers
    calls = len(host.calls)
    d.finalize(process)  # idempotent: already removed
    assert all(c[1] == "inspect" for c in host.calls[calls:])
    with pytest.raises(DriverError):
        d.stop(process, -1)


def test_output_that_is_not_text_is_kept_all_the_same() -> None:
    def prints(_: list[str], **kw: Any) -> subprocess.CompletedProcess[str]:
        code = r"import sys; sys.stdout.buffer.write(b'the \xff reason')"
        return subprocess.run([sys.executable, "-c", code], **kw)  # noqa: PLW1510, S603

    d = DockerDriver("ballastd-w", probe=cast(CgroupV2Probe, Mock()), runner=prints)
    assert d.output(Mock()) == "the \ufffd reason"


def test_request_stop_uses_the_image_stop_signal(host: DockerHost) -> None:
    d = docker(host, "ballastd-w")
    process = d.launch("w", docker_spec("w", GIB).launch)
    host.containers["ballastd-w"].stop_signal = "SIGINT"
    d.request_stop(process)
    assert host.calls[-1] == ["docker", "kill", "--signal=SIGINT", "ballastd-w"]
    assert d.exit_status(process) is not None


def test_lowercase_stop_signal_is_accepted(host: DockerHost) -> None:
    d = docker(host, "ballastd-w")
    process = d.launch("w", docker_spec("w", GIB).launch)
    host.containers["ballastd-w"].stop_signal = "sigusr1"
    d.request_stop(process)
    assert host.calls[-1] == ["docker", "kill", "--signal=SIGUSR1", "ballastd-w"]


def test_release_verification_after_container_removal(host: DockerHost) -> None:
    d = docker(host, "ballastd-w")
    process = d.launch("w", docker_spec("w", GIB).launch)
    verifier = ReleaseVerifier(d, host)
    assert not verifier.check(process).verified
    d.kill(process)
    exited = verifier.check(process)
    assert (exited.alive, exited.drained, exited.verified) == (False, True, True)
    d.finalize(process)
    gone = verifier.check(process)
    assert (gone.alive, gone.drained, gone.scope) == (False, True, ScopeState.REMOVED)
    assert gone.verified


def test_unknown_container_state_is_never_drained(host: DockerHost) -> None:
    d = docker(host, "ballastd-w")
    process = d.launch("w", docker_spec("w", GIB).launch)
    d.kill(process)
    d.runner = Mock(return_value=subprocess.CompletedProcess([], 1, "", "daemon unreachable"))
    with pytest.raises(DriverError):
        d.is_drained(process)
    with pytest.raises(DriverError):
        d.finalize(process)


def test_reclaim_scope(host: DockerHost) -> None:
    d = docker(host, "ballastd-w")
    assert d.reclaim_scope("w")  # nothing there
    process = d.launch("w", docker_spec("w", GIB).launch)
    cid = host.containers["ballastd-w"].id
    assert d.reclaim_scope("w")
    # Killed first, removed by immutable id only after the cgroup was released.
    verbs = [c[1:] for c in host.calls if c[1] in ("kill", "rm")]
    assert verbs == [["kill", cid], ["rm", cid]]
    assert "ballastd-w" not in host.containers
    assert not d.is_alive(process)
    assert d.is_drained(process)
    # A container that survives removal fails closed, and is retried.
    d.launch("w", docker_spec("w", GIB).launch)
    host.rm_fails = True
    assert not d.reclaim_scope("w")
    host.rm_fails = False
    assert d.reclaim_scope("w")


def test_reclaim_keeps_the_container_while_its_cgroup_is_pinned(host: DockerHost) -> None:
    """Regression: removing first made poll 2 see no container and report success."""
    d = docker(host, "ballastd-w")
    d.launch("w", docker_spec("w", GIB).launch)
    container = host.containers["ballastd-w"]
    scope = DockerHost.scope(container)
    host.pinned.add(scope)
    for _ in range(3):  # every poll: killed, but the scope still pins pages
        assert not d.reclaim_scope("w")
        assert "ballastd-w" in host.containers  # the retry anchor stays
        assert container.status == "exited"
    assert not any(c[1] == "rm" for c in host.calls)
    # A fresh driver (no memory of the PID's cgroup) still finds the scope by id.
    assert not docker(host, "ballastd-w").reclaim_scope("w")
    host.pinned.discard(scope)
    host.scope_states[scope] = ScopeState.RELEASED
    assert d.reclaim_scope("w")
    assert "ballastd-w" not in host.containers
    assert docker(host, "ballastd-w").reclaim_scope("w")


def test_reclaim_checks_the_cgroup_of_an_exited_container(host: DockerHost) -> None:
    """``state.pid == 0`` no longer skips the cgroup check."""
    d = docker(host, "ballastd-w")
    d.launch("w", docker_spec("w", GIB).launch)
    container = host.containers["ballastd-w"]
    host.pinned.add(DockerHost.scope(container))
    host._exit(container, 0)
    assert container.pid == 0
    assert not docker(host, "ballastd-w").reclaim_scope("w")
    assert "ballastd-w" in host.containers


def test_reclaim_never_touches_a_foreign_container(host: DockerHost) -> None:
    host.containers["ballastd-w"] = Container("f" * 64, "ballastd-w", 77, {}, [])
    with pytest.raises(DriverError, match="not owned"):
        docker(host, "ballastd-w").reclaim_scope("w")
    host.containers["ballastd-w"].labels = {WORKLOAD_LABEL: "other"}
    with pytest.raises(DriverError, match="not owned"):
        docker(host, "ballastd-w").reclaim_scope("w")
    assert "ballastd-w" in host.containers
    assert not any(c[1] == "rm" for c in host.calls)


# -- DispatchDriver --------------------------------------------------------------------------


def native_identity(wid: str) -> ProcessIdentity:
    return ProcessIdentity(boot_id=BOOT, pid=99, start_time_ticks=1, cgroup_path=f"/ballast/{wid}")


def test_dispatch_routes_mixed_workloads(host: DockerHost) -> None:
    process = native_mock()
    process.launch.side_effect = lambda wid, spec: native_identity(wid)
    d = dispatch(host, process)
    assert isinstance(d, Driver)
    assert isinstance(d, ScopeOwner)
    assert isinstance(d, Finalizer)
    native_spec = LaunchSpec(argv=("/usr/bin/llama-server",))
    native = d.launch("llama-1", native_spec)
    process.launch.assert_called_once_with("llama-1", native_spec)
    assert host.calls == []
    container = d.launch("vllm-1", docker_spec("vllm", GIB).launch)
    assert container.cgroup_path.startswith("/system.slice/docker-")
    process.launch.assert_called_once()

    calls = len(host.calls)
    for op in ("request_stop", "kill", "is_alive", "is_drained", "exit_status", "finalize"):
        getattr(d, op)(native)
        getattr(process, op).assert_called_once_with(native)
    d.stop(native, 3.0)
    process.stop.assert_called_once_with(native, 3.0)
    assert len(host.calls) == calls  # native operations never call docker

    assert d.is_alive(container)
    d.request_stop(container)
    assert host.calls[-1][:2] == ["docker", "kill"]
    assert not d.is_alive(container)
    assert d.is_drained(container)
    d.finalize(container)
    assert "ballastd-vllm-1" not in host.containers
    for op in ("request_stop", "kill", "is_alive", "finalize"):
        assert getattr(process, op).call_count == 1


def test_dispatch_adopts_containers_after_restart(host: DockerHost) -> None:
    first = dispatch(host)
    container = first.launch("vllm-1", docker_spec("vllm", GIB).launch)
    cid = host.containers["ballastd-vllm-1"].id

    restarted = dispatch(host)  # a new daemon: no memory of the launch
    assert restarted.is_alive(container)
    assert not restarted.is_drained(container)
    restarted.stop(container, 1.0)
    assert host.calls[-1] == ["docker", "stop", "-t", "1", cid]
    assert restarted.is_drained(container)
    assert restarted.exit_status(container) is not None
    restarted.finalize(container)
    assert host.calls[-1] == ["docker", "rm", cid]
    # Removed and forgotten: release still verifies from the cgroup alone.
    again = dispatch(host)
    assert not again.is_alive(container)
    assert again.is_drained(container)
    again.finalize(container)
    assert ReleaseVerifier(again, host).check(container).verified


def test_dispatch_refuses_foreign_scopes(host: DockerHost) -> None:
    d = dispatch(host)
    foreign = ProcessIdentity(
        boot_id=BOOT, pid=5, start_time_ticks=5, cgroup_path="/user.slice/session-1.scope"
    )
    with pytest.raises(DriverError, match="foreign"):
        d.kill(foreign)
    unmanaged = Container("e" * 64, "someone-elses", 6, {}, [])
    host.containers[unmanaged.name] = unmanaged
    identity = foreign.model_copy(update={"cgroup_path": DockerHost.scope(unmanaged)})
    with pytest.raises(DriverError, match="not managed"):
        d.kill(identity)
    assert unmanaged.status == "running"


def test_dispatch_reclaims_by_kind(host: DockerHost) -> None:
    process = native_mock()
    process.launch.side_effect = lambda wid, spec: native_identity(wid)
    process.reclaim_scope.return_value = True
    d = dispatch(host, process)
    d.launch("llama-1", LaunchSpec(argv=("/bin/llama",)))
    assert d.reclaim_scope("llama-1")
    assert host.calls == []  # a native launch never needs docker

    host.containers["ballastd-vllm-1"] = Container("d" * 64, "ballastd-vllm-1", 0, {}, [])
    host.containers["ballastd-vllm-1"].labels = {WORKLOAD_LABEL: "vllm-1"}
    host.containers["ballastd-vllm-1"].status = "created"
    # Unknown kind (after a restart): both the native scope and the container.
    process.reclaim_scope.reset_mock()
    assert d.reclaim_scope("vllm-1")
    process.reclaim_scope.assert_called_once_with("vllm-1")
    assert "ballastd-vllm-1" not in host.containers
    process.reclaim_scope.return_value = False
    assert not d.reclaim_scope("other")


def test_dispatch_never_calls_docker_on_hosts_without_it(host: DockerHost) -> None:
    process = native_mock()
    process.launch.side_effect = lambda wid, spec: native_identity(wid)
    process.reclaim_scope.return_value = True
    d = dispatch(host, process, installed=False)
    native = d.launch("llama-1", LaunchSpec(argv=("/bin/llama",)))
    d.kill(native)
    d.finalize(native)
    assert d.reclaim_scope("llama-1")
    assert DispatchDriver(  # unknown kind after a restart, no docker CLI: native scope only
        cast(ProcessDriver, process), lambda ref: docker(host, ref), docker_installed=lambda: False
    ).reclaim_scope("starting-9")
    assert host.calls == []


def test_dispatch_targets_the_container_id_not_its_name(host: DockerHost) -> None:
    d = dispatch(host)
    process = d.launch("vllm-1", docker_spec("vllm", GIB).launch)
    container = host.containers.pop("ballastd-vllm-1")
    # Someone renames ours and starts a foreign container under the old name.
    container.name = "renamed"
    host.containers["renamed"] = container
    host.containers["ballastd-vllm-1"] = Container("9" * 64, "ballastd-vllm-1", 1, {}, [])
    d.kill(process)
    assert host.calls[-1] == ["docker", "kill", container.id]
    assert host.containers["ballastd-vllm-1"].status == "running"
    d.finalize(process)
    assert "renamed" not in host.containers
    assert "ballastd-vllm-1" in host.containers


def test_dispatch_launch_failure_is_reclaimable(host: DockerHost) -> None:
    process = native_mock()
    d = dispatch(host, process)
    real_call = host.__call__

    def created_but_not_started(argv: list[str], **kw: Any) -> subprocess.CompletedProcess[str]:
        result = real_call(argv, **kw)
        if argv[1] == "run":
            c = host.containers[argv[argv.index("--name") + 1]]
            host._exit(c, 127)
            return subprocess.CompletedProcess(argv, 125, "", "could not select device driver")
        return result

    d._docker = lambda ref: DockerDriver(
        ref, probe=cast(CgroupV2Probe, host), runner=created_but_not_started
    )
    with pytest.raises(DriverError):
        d.launch("vllm-1", docker_spec("vllm", GIB).launch)
    assert d.reclaim_scope("vllm-1")
    process.reclaim_scope.assert_not_called()  # known docker launch
    assert "ballastd-vllm-1" not in host.containers


# -- runtime wiring --------------------------------------------------------------------------


def _config(tmp_path: Path, *workloads: WorkloadSpec) -> DaemonConfig:
    return DaemonConfig.model_validate(
        {
            "state_dir": str(tmp_path / "state"),
            "daemon": {"driver": "process", "cgroup_parent": "/ballast"},
            "topology": {
                "pools": [
                    {
                        "id": "unified",
                        "kind": "unified",
                        "capacity_bytes": "64GiB",
                        "floor_bytes": "4GiB",
                    }
                ],
                "domains": [{"id": "host", "kind": "host", "pool": "unified"}],
            },
            "workloads": [w.model_dump() for w in workloads],
        }
    )


NATIVE = WorkloadSpec.model_validate(
    {"name": "llm", "launch": {"argv": ["/bin/true"]}, "charges": {"host": GIB}}
)


@linux_only
def test_process_mode_always_dispatches(tmp_path: Path) -> None:
    """A container stays managed after its profile is removed (native-only config)."""
    for workloads in ((NATIVE,), (NATIVE, docker_spec("vllm", GIB))):
        driver = build_components(_config(tmp_path, *workloads), "process").driver
        assert isinstance(driver, DispatchDriver)
        assert driver.process.parent == "/ballast"


@pytest.mark.parametrize(
    ("scope", "allowed"),
    [
        (f"/system.slice/docker-{'a' * 64}.scope", True),
        (f"/docker/{'a' * 64}", True),
        ("/ballast.slice/llm-1.scope", False),
    ],
)
def test_launch_context_accepts_container_scopes(tmp_path: Path, scope: str, allowed: bool) -> None:
    """Recognised by path: no docker profile needs to remain configured."""
    sim = SimHost(UMA)
    sim.fake.scope_for = lambda workload_id: scope  # type: ignore[method-assign]
    (tmp_path / "state").mkdir(mode=0o700)
    store = StateStore.create(tmp_path / "state" / "ballastd.db")
    try:
        orch = make_orchestrator(sim, store, [NATIVE])
        asyncio.run(orch.acquire("llm", "agent", workload_id="llm-1"))
        runtime = DaemonRuntime(
            ServerSettings(config=_config(tmp_path, NATIVE), driver="process", tcp=False)
        )
        if allowed:
            runtime._check_launch_context(store)
            assert (tmp_path / "state" / "launch-context").read_text() == "process /ballast"
        else:
            with pytest.raises(RecoveryBlocked, match="outside"):
                runtime._check_launch_context(store)
    finally:
        store.close()


# -- end to end: accounting and eviction -----------------------------------------------------


@pytest.fixture
def store(tmp_path: Path) -> Iterator[StateStore]:
    s = make_store(tmp_path)
    yield s
    s.close()


UMA_HOST = Topology.unified(capacity_bytes=64 * GIB, floor_bytes=4 * GIB)


def docker_orchestrator(
    host: DockerHost, store: StateStore, specs: list[WorkloadSpec]
) -> Orchestrator:
    return Orchestrator(
        store=store,
        ledger=ChargeLedger(UMA_HOST),
        driver=dispatch(host),
        sweeper=ProbeSweepSource(UMA_HOST, host, host, None),
        cgroups=host,
        specs=specs,
        boot_id=BOOT,
        config=FAST,
        clock=ManualClock(),
    )


def test_container_memory_is_credited_once_and_evicted_cleanly(
    host: DockerHost, store: StateStore
) -> None:
    """The dogfooding bug: 38 GiB vLLM container + a 40 GiB model on a 64 GiB UMA host."""
    vllm = docker_spec("vllm", 38 * GIB)
    big = docker_spec("big", 40 * GIB)
    host.usage_by_name[container_name("vllm-1")] = 33 * GIB
    host.usage_by_name[container_name("big-1")] = 39 * GIB
    orch = docker_orchestrator(host, store, [vllm, big])

    async def scenario() -> None:
        first = await orch.acquire("vllm", "agent", workload_id="vllm-1")
        assert first.lease.process is not None
        assert first.lease.process.cgroup_path.startswith("/system.slice/docker-")
        await orch.sweep()
        unified = orch.status().headroom["unified"]
        # MemAvailable already lost 33 GiB; only the unused 5 GiB of the charge is debt.
        assert unified.observed_available == 31 * GIB
        assert unified.debt == 5 * GIB
        assert unified.headroom == 26 * GIB
        assert orch.ledger.entry("vllm-1").usage == {"host": 33 * GIB}

        vllm_id = host.containers[container_name("vllm-1")].id
        plan = orch.plan("big")
        assert plan.feasible
        assert plan.victims == ("vllm-1",)
        result = await orch.acquire("big", "agent", workload_id="big-1")
        assert result.evicted == ("vllm-1",)
        record = store.get_workload("vllm-1")
        assert record is not None
        assert record.state is WorkloadState.STOPPED
        # Stopped through docker (by immutable id) and removed: no orphaned GPU container.
        assert container_name("vllm-1") not in host.containers
        assert ["docker", "kill", "--signal=SIGTERM", vllm_id] in host.calls
        await orch.sweep()
        assert orch.status().headroom["unified"].observed_available == 25 * GIB

        await orch.release(result.lease.lease_id, "agent")
        assert container_name("big-1") not in host.containers
        assert host.meminfo.mem_available == 64 * GIB
        assert orch.ledger.entries() == ()

    asyncio.run(scenario())


def test_stubborn_container_is_killed_after_grace(host: DockerHost, store: StateStore) -> None:
    vllm = docker_spec("vllm", 8 * GIB)
    orch = docker_orchestrator(host, store, [vllm])

    async def scenario() -> None:
        lease = (await orch.acquire("vllm", "agent", workload_id="vllm-1")).lease
        host.containers[container_name("vllm-1")].ignores_signal = True
        record = await orch.release(lease.lease_id, "agent")
        assert record.state is WorkloadState.STOPPED
        names = [c[1] for c in host.calls]
        assert names.count("kill") == 2  # graceful signal, then SIGKILL
        assert container_name("vllm-1") not in host.containers

    asyncio.run(scenario())
