from __future__ import annotations

import os
from collections.abc import Iterator

import pytest
from hypothesis import HealthCheck, settings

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
