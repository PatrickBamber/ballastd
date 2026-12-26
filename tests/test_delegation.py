"""Delegated cgroups (``cgroup_parent = "auto"``): resolution, doctor, init and serve.

Every cgroup tree here is a plain directory under ``tmp_path``; nothing reads
or writes the host's ``/sys/fs/cgroup`` or moves the test process.
"""

from __future__ import annotations

import os
import sys
import tomllib
from pathlib import Path
from unittest.mock import Mock

import pytest
from click.testing import CliRunner
from pydantic import ValidationError

from ballastd import cli
from ballastd.config import DaemonConfig, DaemonOptions, DriverKind, concrete_cgroup_parent
from ballastd.delegation import (
    AutoDelegation,
    delegation_base,
    parse_proc_cgroup,
    prepare_delegated_subtree,
    read_self_cgroup,
    resolve_auto,
    resolve_config_cgroups,
    service_cgroup,
    user_delegation_available,
    user_manager_cgroup,
    workloads_problem,
)
from ballastd.doctor import CheckStatus, run_doctor
from ballastd.errors import ConfigError
from ballastd.hostsetup import render_config
from ballastd.probes import HardwareDetector, NvmlProbe
from tests.helpers import UMA

needs_permissions = pytest.mark.skipif(
    sys.platform == "win32" or os.geteuid() == 0, reason="needs enforced POSIX file modes"
)

UID = 4242
SERVICE = service_cgroup(UID)
BOOT = "11111111-2222-4333-8444-555555555555"


def put(path: Path, value: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(value)


def cgroup_dir(root: Path, group: str, *, controllers: str = "cpu memory pids") -> Path:
    directory = root / group.lstrip("/")
    put(directory / "cgroup.controllers", controllers)
    put(directory / "cgroup.subtree_control", "")
    put(directory / "cgroup.procs", "")
    return directory


@pytest.fixture
def roots(tmp_path: Path) -> tuple[Path, Path]:
    proc = tmp_path / "proc"
    put(proc / "sys/kernel/random/boot_id", BOOT)
    put(
        proc / "meminfo",
        "MemTotal: 134217728 kB\nMemAvailable: 100663296 kB\nSwapTotal: 0 kB\nSwapFree: 0 kB\n",
    )
    put(
        proc / "pressure/memory",
        "some avg10=0.5 avg60=0 avg300=0 total=4\nfull avg10=0 avg60=0 avg300=0 total=2\n",
    )
    put(proc / "vmstat", "pgmajfault 1\nworkingset_refault_anon 2\nworkingset_refault_file 3\n")
    put(proc / "self/cgroup", "0::/user.slice/user-4242.slice/session-1.scope\n")
    cg = tmp_path / "sys/fs/cgroup"
    put(cg / "cgroup.controllers", "cpu memory pids dmem")
    put(cg / "dmem.capacity", "drm/0000:01:00.0/vram0 1073741824\n")
    return proc, cg


def service_tree(cg: Path, *, supervisor: bool = True) -> Path:
    """The delegated unit cgroup as the kernel shows it, incl. an empty ``workloads``."""
    base = cgroup_dir(cg, SERVICE)
    if supervisor:
        cgroup_dir(cg, f"{SERVICE}/supervisor")
    cgroup_dir(cg, f"{SERVICE}/workloads")
    return base


def in_cgroup(proc: Path, group: str) -> None:
    put(proc / "self/cgroup", f"0::{group}\n")


def detector(proc: Path, cg: Path) -> HardwareDetector:
    return HardwareDetector(
        proc,
        cg.parent.parent,
        nvidia=NvmlProbe(Mock(side_effect=FileNotFoundError), use_nvml=False),
    )


def auto_config(tmp_path: Path) -> DaemonConfig:
    text = render_config(UMA, state_dir=str(tmp_path / "state"), cgroup_parent="auto")
    return DaemonConfig.model_validate(tomllib.loads(text))


# -- pure helpers --------------------------------------------------------------------


def test_parse_proc_cgroup() -> None:
    assert parse_proc_cgroup("12:pids:/x\n0::/a/b.service\n") == "/a/b.service"
    for bad in ("", "1:memory:/x\n", "0::/a\n0::/b\n", "0::relative\n"):
        with pytest.raises(ConfigError):
            parse_proc_cgroup(bad)


def test_read_self_cgroup_missing(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="cannot read"):
        read_self_cgroup(tmp_path)


def test_delegation_base_and_service_paths() -> None:
    assert delegation_base(f"{SERVICE}/supervisor") == SERVICE
    assert delegation_base(SERVICE) == SERVICE
    assert delegation_base("/supervisor") == "/supervisor"
    assert SERVICE == ("/user.slice/user-4242.slice/user@4242.service/app.slice/ballastd.service")
    assert service_cgroup(0) == "/system.slice/ballastd.service"
    assert user_manager_cgroup(7) == "/user.slice/user-7.slice/user@7.service"


def test_config_accepts_auto_and_paths_only() -> None:
    assert DaemonOptions.model_validate({"cgroup_parent": "auto"}).cgroup_parent == "auto"
    assert DaemonOptions().cgroup_parent == "/ballast"
    for bad in ("Auto", "relative", "/", "/a/../b", "/a/"):
        with pytest.raises(ValidationError):
            DaemonOptions.model_validate({"cgroup_parent": bad})
    with pytest.raises(ConfigError, match="resolved"):
        concrete_cgroup_parent(DaemonOptions.model_validate({"cgroup_parent": "auto"}))
    assert concrete_cgroup_parent(DaemonOptions()) == "/ballast"


def test_user_delegation_available(tmp_path: Path) -> None:
    cg = tmp_path / "cg"
    assert not user_delegation_available(cg, UID)
    manager = cgroup_dir(cg, user_manager_cgroup(UID), controllers="cpu pids")
    assert not user_delegation_available(cg, UID)
    put(manager / "cgroup.controllers", "cpu memory pids")
    assert user_delegation_available(cg, UID)  # app.slice not created yet
    cgroup_dir(cg, f"{user_manager_cgroup(UID)}/app.slice", controllers="pids")
    assert not user_delegation_available(cg, UID)
    assert not user_delegation_available(cg, 0)
    cgroup_dir(cg, "/system.slice")
    assert user_delegation_available(cg, 0)


# -- resolve / prepare ---------------------------------------------------------------


def test_resolve_auto_from_supervisor_leaf(roots: tuple[Path, Path]) -> None:
    proc, cg = roots
    base = service_tree(cg)
    in_cgroup(proc, f"{SERVICE}/supervisor")
    resolved = resolve_auto(cg, proc, pid=99)
    assert resolved == AutoDelegation(
        self_cgroup=f"{SERVICE}/supervisor",
        base=SERVICE,
        parent=f"{SERVICE}/workloads",
        migrate=False,
    )
    prepare_delegated_subtree(resolved, cg, pid=99)
    assert (cg / SERVICE.lstrip("/") / "cgroup.subtree_control").read_text() == "+memory"
    assert (cg / SERVICE.lstrip("/") / "supervisor/cgroup.procs").read_text() == ""
    assert (base / "workloads/cgroup.subtree_control").read_text() == "+memory"


def test_resolve_auto_migrates_sole_member(roots: tuple[Path, Path]) -> None:
    proc, cg = roots
    base = service_tree(cg, supervisor=False)
    put(base / "cgroup.procs", "99\n")
    in_cgroup(proc, SERVICE)
    resolved = resolve_auto(cg, proc, pid=99)
    assert resolved.migrate
    assert resolved.supervisor == f"{SERVICE}/supervisor"
    prepare_delegated_subtree(resolved, cg, pid=99)
    assert (base / "supervisor/cgroup.procs").read_text() == "99\n"
    assert (base / "cgroup.subtree_control").read_text() == "+memory"
    # Idempotent: memory already enabled is left alone.
    put(base / "cgroup.subtree_control", "memory")
    prepare_delegated_subtree(resolved, cg, pid=99)
    assert (base / "cgroup.subtree_control").read_text() == "memory"


def test_resolve_auto_refuses_shared_cgroup(roots: tuple[Path, Path]) -> None:
    proc, cg = roots
    scope = cgroup_dir(cg, "/user.slice/user-4242.slice/user@4242.service/app.slice/t.scope")
    put(scope / "cgroup.procs", "99\n100\n")
    in_cgroup(proc, "/user.slice/user-4242.slice/user@4242.service/app.slice/t.scope")
    with pytest.raises(ConfigError, match="exactly this daemon"):
        resolve_auto(cg, proc, pid=99)


@pytest.mark.parametrize(
    ("procs", "match"),
    [
        (None, "cannot read"),
        ("", "exactly this daemon"),
        ("100\n", "exactly this daemon"),
        ("99\nabc\n", "malformed"),
        ("0\n", "malformed"),
        (b"\xff", "cannot read"),
    ],
)
def test_migration_requires_exact_readable_membership(
    roots: tuple[Path, Path], procs: str | bytes | None, match: str
) -> None:
    """Fail closed: never migrate unless cgroup.procs reads exactly {our pid}."""
    proc, cg = roots
    base = service_tree(cg, supervisor=False)
    if procs is None:
        (base / "cgroup.procs").unlink()
    elif isinstance(procs, bytes):
        (base / "cgroup.procs").write_bytes(procs)
    else:
        put(base / "cgroup.procs", procs)
    in_cgroup(proc, SERVICE)
    with pytest.raises(ConfigError, match=match):
        resolve_auto(cg, proc, pid=99)


@pytest.mark.parametrize(
    ("setup", "match"),
    [
        ("procs", "has member processes"),
        ("controllers", "memory controller is not available"),
        ("missing", "memory controller is not available"),
    ],
)
def test_prepare_verifies_workloads_child(roots: tuple[Path, Path], setup: str, match: str) -> None:
    proc, cg = roots
    base = service_tree(cg)
    workloads = base / "workloads"
    if setup == "procs":
        put(workloads / "cgroup.procs", "1234\n")
    elif setup == "controllers":
        put(workloads / "cgroup.controllers", "pids")
    else:  # created by prepare, but the kernel shows no memory controller
        for child in workloads.iterdir():
            child.unlink()
        workloads.rmdir()
    in_cgroup(proc, f"{SERVICE}/supervisor")
    resolved = resolve_auto(cg, proc, pid=99)
    with pytest.raises(ConfigError, match=match):
        prepare_delegated_subtree(resolved, cg, pid=99)
    control = workloads / "cgroup.subtree_control"
    assert not control.exists() or "memory" not in control.read_text()


def test_workloads_problem_before_creation(tmp_path: Path) -> None:
    cg = tmp_path / "cg"
    base = cgroup_dir(cg, SERVICE)
    assert workloads_problem(cg, SERVICE) is None
    put(base / "cgroup.procs", "5\n")
    assert "supervisor leaf" in (workloads_problem(cg, SERVICE) or "")
    put(base / "cgroup.subtree_control", "memory")
    assert workloads_problem(cg, SERVICE) is None
    put(base / "cgroup.subtree_control", "")
    put(base / "cgroup.procs", "x")
    assert "malformed" in (workloads_problem(cg, SERVICE) or "")


@pytest.mark.parametrize(
    ("group", "controllers", "match"),
    [
        ("/", "memory", "root cgroup"),
        ("/missing.scope", None, "not writable"),
        (SERVICE, "cpu pids", "memory controller is not delegated"),
    ],
)
def test_resolve_auto_refusals(
    roots: tuple[Path, Path], group: str, controllers: str | None, match: str
) -> None:
    proc, cg = roots
    if controllers is not None and group != "/":
        cgroup_dir(cg, group, controllers=controllers)
    in_cgroup(proc, group)
    with pytest.raises(ConfigError, match=match):
        resolve_auto(cg, proc, pid=99)


@needs_permissions
def test_resolve_auto_refuses_read_only_cgroup(roots: tuple[Path, Path]) -> None:
    proc, cg = roots
    base = cgroup_dir(cg, SERVICE)
    in_cgroup(proc, SERVICE)
    base.chmod(0o555)
    try:
        with pytest.raises(ConfigError, match="not writable"):
            resolve_auto(cg, proc, pid=99)
    finally:
        base.chmod(0o755)


def test_prepare_reports_write_failure(tmp_path: Path) -> None:
    resolved = AutoDelegation("/a/supervisor", "/a", "/a/workloads", migrate=True)
    with pytest.raises(ConfigError, match="cannot prepare"):
        prepare_delegated_subtree(resolved, tmp_path / "absent", pid=1)


@pytest.mark.usefixtures("simulated_linux")
def test_resolve_config_cgroups(roots: tuple[Path, Path], tmp_path: Path) -> None:
    proc, cg = roots
    cfg = auto_config(tmp_path)
    assert resolve_config_cgroups(cfg, "fake", cg, proc) is cfg
    assert resolve_config_cgroups(cfg, "demo", cg, proc) is cfg
    explicit = DaemonConfig.model_validate(
        {**cfg.model_dump(), "daemon": {"cgroup_parent": "/delegated"}}
    )
    assert resolve_config_cgroups(explicit, "process", cg, proc) is explicit
    service_tree(cg)
    in_cgroup(proc, f"{SERVICE}/supervisor")
    resolved = resolve_config_cgroups(cfg, "process", cg, proc, pid=99)
    assert resolved.daemon.cgroup_parent == f"{SERVICE}/workloads"
    assert resolved.topology == cfg.topology
    in_cgroup(proc, "/")
    with pytest.raises(ConfigError):
        resolve_config_cgroups(cfg, "process", cg, proc, pid=99)


def test_a_resolved_config_has_no_setting_that_the_file_did_not_have(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("ballastd.hostos.is_macos", lambda: False)
    monkeypatch.setattr("ballastd.hostos.is_windows", lambda: True)
    given = auto_config(tmp_path).model_dump(exclude_unset=True)
    given["daemon"]["idle_after_s"] = 600.0
    resolved = resolve_config_cgroups(DaemonConfig.model_validate(given), "process")
    assert resolved.daemon.cgroup_parent == "/workloads"
    assert resolved.configured_auto_settings().idle_after_s == 600.0
    assert resolved.auto_optimise.model_fields_set == set()


# -- doctor --------------------------------------------------------------------------


def _delegation(report_checks: object) -> tuple[CheckStatus, str]:
    check = next(c for c in report_checks if c.name == "cgroup_delegation")  # type: ignore[attr-defined]
    return check.status, check.detail


@pytest.mark.usefixtures("simulated_linux")
def test_doctor_auto_predicts_user_service_with_zero_warnings(
    roots: tuple[Path, Path], tmp_path: Path
) -> None:
    proc, cg = roots
    cgroup_dir(cg, user_manager_cgroup(UID))
    cgroup_dir(cg, f"{user_manager_cgroup(UID)}/app.slice")
    report = run_doctor(
        detector(proc, cg), config=auto_config(tmp_path), proc_root=proc, cgroup_root=cg, uid=UID
    )
    assert report.ok
    assert [c for c in report.checks if c.status is not CheckStatus.OK] == []
    status, detail = _delegation(report.checks)
    assert status is CheckStatus.OK
    assert f"{SERVICE}/workloads" in detail


@pytest.mark.usefixtures("simulated_linux")
def test_doctor_auto_checks_running_service(roots: tuple[Path, Path], tmp_path: Path) -> None:
    proc, cg = roots
    cgroup_dir(cg, SERVICE)
    status, detail = _delegation(
        run_doctor(
            detector(proc, cg),
            config=auto_config(tmp_path),
            proc_root=proc,
            cgroup_root=cg,
            uid=UID,
        ).checks
    )
    assert status is CheckStatus.OK
    assert "delegated to this user" in detail
    put(cg / SERVICE.lstrip("/") / "cgroup.controllers", "pids")
    status, detail = _delegation(
        run_doctor(
            detector(proc, cg),
            config=auto_config(tmp_path),
            proc_root=proc,
            cgroup_root=cg,
            uid=UID,
        ).checks
    )
    assert status is CheckStatus.WARN
    assert "memory controller" in detail


@pytest.mark.usefixtures("simulated_linux")
def test_doctor_auto_inside_the_daemon(roots: tuple[Path, Path], tmp_path: Path) -> None:
    """``GET /doctor`` runs in the daemon itself, in the supervisor leaf."""
    proc, cg = roots
    cgroup_dir(cg, SERVICE)
    cgroup_dir(cg, f"{SERVICE}/supervisor")
    in_cgroup(proc, f"{SERVICE}/supervisor")
    status, detail = _delegation(
        run_doctor(
            detector(proc, cg), config=auto_config(tmp_path), proc_root=proc, cgroup_root=cg
        ).checks
    )
    assert status is CheckStatus.OK
    assert "running daemon" in detail
    put(cg / SERVICE.lstrip("/") / "cgroup.controllers", "pids")
    status, _ = _delegation(
        run_doctor(
            detector(proc, cg), config=auto_config(tmp_path), proc_root=proc, cgroup_root=cg
        ).checks
    )
    assert status is CheckStatus.WARN


@pytest.mark.usefixtures("simulated_linux")
def test_doctor_auto_without_user_manager_warns(roots: tuple[Path, Path], tmp_path: Path) -> None:
    proc, cg = roots
    status, detail = _delegation(
        run_doctor(
            detector(proc, cg),
            config=auto_config(tmp_path),
            proc_root=proc,
            cgroup_root=cg,
            uid=UID,
        ).checks
    )
    assert status is CheckStatus.WARN
    assert "ballast service install" in detail
    (proc / "self/cgroup").unlink()
    status, detail = _delegation(
        run_doctor(
            detector(proc, cg),
            config=auto_config(tmp_path),
            proc_root=proc,
            cgroup_root=cg,
            uid=UID,
        ).checks
    )
    assert status is CheckStatus.WARN
    assert "auto:" in detail


@pytest.mark.usefixtures("simulated_linux")
@needs_permissions
def test_doctor_auto_service_not_writable(roots: tuple[Path, Path], tmp_path: Path) -> None:
    proc, cg = roots
    base = cgroup_dir(cg, SERVICE)
    base.chmod(0o555)
    try:
        status, detail = _delegation(
            run_doctor(
                detector(proc, cg),
                config=auto_config(tmp_path),
                proc_root=proc,
                cgroup_root=cg,
                uid=UID,
            ).checks
        )
    finally:
        base.chmod(0o755)
    assert status is CheckStatus.WARN
    assert "Delegate=yes" in detail


@pytest.mark.usefixtures("simulated_linux")
def test_doctor_auto_root_without_system_slice_warns(
    roots: tuple[Path, Path], tmp_path: Path
) -> None:
    """uid 0 must not fall back to the cgroup root and report OK."""
    proc, cg = roots
    status, detail = _delegation(
        run_doctor(
            detector(proc, cg), config=auto_config(tmp_path), proc_root=proc, cgroup_root=cg, uid=0
        ).checks
    )
    assert status is CheckStatus.WARN
    assert "/system.slice" in detail
    cgroup_dir(cg, "/system.slice")
    status, detail = _delegation(
        run_doctor(
            detector(proc, cg), config=auto_config(tmp_path), proc_root=proc, cgroup_root=cg, uid=0
        ).checks
    )
    assert status is CheckStatus.OK
    assert "/system.slice/ballastd.service/workloads" in detail


@pytest.mark.usefixtures("simulated_linux")
@needs_permissions
def test_non_writable_user_slice_is_not_delegation(
    roots: tuple[Path, Path], tmp_path: Path
) -> None:
    proc, cg = roots
    cgroup_dir(cg, user_manager_cgroup(UID))
    app = cgroup_dir(cg, f"{user_manager_cgroup(UID)}/app.slice")
    app.chmod(0o555)
    try:
        assert not user_delegation_available(cg, UID)
        status, detail = _delegation(
            run_doctor(
                detector(proc, cg),
                config=auto_config(tmp_path),
                proc_root=proc,
                cgroup_root=cg,
                uid=UID,
            ).checks
        )
    finally:
        app.chmod(0o755)
    assert status is CheckStatus.WARN
    assert "writable" in detail
    assert user_delegation_available(cg, UID)


@pytest.mark.usefixtures("simulated_linux")
@pytest.mark.parametrize("inside", [False, True])
def test_doctor_auto_flags_unusable_workloads_child(
    roots: tuple[Path, Path], tmp_path: Path, inside: bool
) -> None:
    proc, cg = roots
    base = service_tree(cg)
    put(base / "workloads/cgroup.procs", "4321\n")
    if inside:
        in_cgroup(proc, f"{SERVICE}/supervisor")
    status, detail = _delegation(
        run_doctor(
            detector(proc, cg),
            config=auto_config(tmp_path),
            proc_root=proc,
            cgroup_root=cg,
            uid=UID,
        ).checks
    )
    assert status is CheckStatus.WARN
    assert "workloads has member processes" in detail


@pytest.mark.usefixtures("simulated_linux")
def test_doctor_cli_reads_config_from_env(
    roots: tuple[Path, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    proc, cg = roots
    cgroup_dir(cg, user_manager_cgroup(os.getuid()))
    config = tmp_path / "ballastd.toml"
    config.write_text(render_config(UMA, state_dir="state", cgroup_parent="auto"))
    monkeypatch.setenv("BALLASTD_CONFIG", str(config))
    result = CliRunner().invoke(
        cli.main,
        ["doctor", "--json", "--proc-root", str(proc), "--sys-root", str(cg.parent.parent)],
    )
    assert result.exit_code == 0, result.output
    assert '"cgroup_delegation"' in result.output
    assert "auto ->" in result.output


# -- init ----------------------------------------------------------------------------


@pytest.mark.usefixtures("simulated_linux")
def test_init_detect_emits_auto_when_user_delegation_exists(
    roots: tuple[Path, Path], tmp_path: Path
) -> None:
    proc, cg = roots
    sys_root = cg.parent.parent
    plain = CliRunner().invoke(
        cli.main, ["init", "--detect", "--proc-root", str(proc), "--sys-root", str(sys_root)]
    )
    assert plain.exit_code == 0, plain.output
    assert "cgroup_parent" not in tomllib.loads(plain.output)["daemon"]
    assert '# cgroup_parent = "auto"' in plain.output
    cgroup_dir(cg, user_manager_cgroup(os.getuid()))
    detected = CliRunner().invoke(
        cli.main, ["init", "--detect", "--proc-root", str(proc), "--sys-root", str(sys_root)]
    )
    assert detected.exit_code == 0, detected.output
    assert tomllib.loads(detected.output)["daemon"]["cgroup_parent"] == "auto"
    assert "ballast service install" in detected.output
    demo = CliRunner().invoke(
        cli.main,
        ["init", "--detect", "--driver", "demo", "--proc-root", str(proc), "--sys-root",
         str(sys_root)],
    )  # fmt: skip
    assert "cgroup_parent" not in tomllib.loads(demo.output)["daemon"]


def test_render_config_explicit_parent() -> None:
    text = render_config(UMA, cgroup_parent="/delegated/ballast")
    assert tomllib.loads(text)["daemon"]["cgroup_parent"] == "/delegated/ballast"


# -- serve ---------------------------------------------------------------------------


@pytest.mark.usefixtures("simulated_linux")
def test_serve_refuses_unresolvable_auto(
    roots: tuple[Path, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``serve`` fails closed (exit 2) before binding when ``auto`` cannot resolve."""
    proc, cg = roots
    config = tmp_path / "ballastd.toml"
    config.write_text(render_config(UMA, state_dir="state", cgroup_parent="auto"))

    def fake_roots(cfg: DaemonConfig, driver: DriverKind) -> DaemonConfig:
        return resolve_config_cgroups(cfg, driver, cg, proc, pid=99)

    monkeypatch.setattr(cli, "resolve_config_cgroups", fake_roots)
    result = CliRunner().invoke(cli.main, ["serve", "--config", str(config)])
    assert result.exit_code == cli.EXIT_INVALID
    assert "ballast service install" in result.output
    assert not (tmp_path / "state").exists()


def test_serve_validates_inputs_before_touching_cgroups(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Bind safety, --no-tcp and token env are checked before "auto" may move the process."""
    config = tmp_path / "ballastd.toml"
    config.write_text(render_config(UMA, state_dir="state", cgroup_parent="auto"))
    calls: list[str] = []

    def record(cfg: DaemonConfig, driver: DriverKind) -> DaemonConfig:
        calls.append(driver)
        raise ConfigError("must not be reached")

    monkeypatch.setattr(cli, "resolve_config_cgroups", record)
    monkeypatch.delenv("BALLASTD_READ_TOKEN", raising=False)
    monkeypatch.delenv("BALLASTD_MUTATE_TOKEN", raising=False)
    for args, env in (
        (["--host", "0.0.0.0"], {}),
        (["--no-tcp"], {}),
        ([], {"BALLASTD_MUTATE_TOKEN": "short"}),
    ):
        result = CliRunner().invoke(cli.main, ["serve", "--config", str(config), *args], env=env)
        assert result.exit_code == cli.EXIT_INVALID, result.output
        assert "must not be reached" not in result.output
    assert calls == []
