from __future__ import annotations

import os
import sys
from collections.abc import Iterator

import pytest
from hypothesis import HealthCheck, settings

from ballastd import hostos

LINUX_MODULES = (
    "test_attribution_api.py",
    "test_clientconf.py",
    "test_delegation.py",
    "test_docker_workloads.py",
    "test_drivers_linux.py",
    "test_e2e_daemon.py",
    "test_envfile.py",
    "test_host_tools.py",
    "test_lease_cli.py",
    "test_probes_linux.py",
    "test_release_semantics.py",
    "test_service.py",
    "test_unified_usage.py",
    "test_windows_portability.py",
)
"""Modules about cgroups, procfs, systemd or POSIX file modes, and the one that
simulates Windows on a POSIX host. On Windows ``test_windows_process`` and
``test_windows_gpu`` run against the real system instead."""

collect_ignore = list(LINUX_MODULES) if sys.platform == "win32" else []


def pytest_collection_modifyitems(items: list[pytest.Item]) -> None:
    """Skip those modules also if one is named on the command line, which overrides
    ``collect_ignore``."""
    if not hostos.is_windows():
        return
    for item in items:
        if item.path.name in LINUX_MODULES:
            item.add_marker(pytest.mark.skip(reason="needs or simulates on a POSIX host"))


settings.register_profile(
    "default",
    max_examples=200,
    deadline=None,
    suppress_health_check=[HealthCheck.too_slow],
)
settings.register_profile("ci", parent=settings.get_profile("default"), max_examples=1000)
settings.load_profile(os.environ.get("HYPOTHESIS_PROFILE", "default"))


_CLIENT_ENV = (
    "BALLAST_URL",
    "BALLAST_UDS",
    "BALLAST_TOKEN",
    "BALLASTD_TOKEN",
    "BALLASTD_READ_TOKEN",
    "BALLASTD_MUTATE_TOKEN",
)


@pytest.fixture(autouse=True, scope="session")
def _isolated_client_config(tmp_path_factory: pytest.TempPathFactory) -> Iterator[None]:
    """Never let a test (or a CLI subprocess) read this host's real ballastd config/tokens.

    The client falls back to ``$XDG_CONFIG_HOME/ballastd/ballastd.{toml,env}``
    and to the daemon token variables; point it at an empty directory and clear
    them. Session-scoped, so it is in place before any module-scoped fixture.
    """
    with pytest.MonkeyPatch.context() as mp:
        mp.setenv("XDG_CONFIG_HOME", str(tmp_path_factory.mktemp("xdg-config")))
        for name in _CLIENT_ENV:
            mp.delenv(name, raising=False)
        # Never create real systemd scopes on this host (tests opt in with a fake one).
        mp.setenv("BALLAST_SCOPE", "0")
        yield
