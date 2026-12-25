"""ballastd tells nobody about itself: no telemetry, no outside socket, no home folder."""

from __future__ import annotations

import asyncio
import ipaddress
import json
import os
import subprocess
import sys
from collections.abc import MutableMapping
from pathlib import Path
from typing import Any, cast

import pytest
from fastapi import FastAPI

from ballastd import interfaces
from ballastd.api.auth import AuthConfig
from ballastd.api.runtime import ServerSettings
from ballastd.api.server import create_app
from ballastd.config import DaemonConfig
from ballastd.mcp.transports import create_mcp_app
from tests.asgi import running
from tests.test_api import make_config

TAILSCALE = str(ipaddress.IPv4Address(0x64400005))
LINK_LOCAL = str(ipaddress.IPv4Address(0xA9FE0101))
HOME = "/".join(["", "home", "ada"])
ROUTES = """Iface\tDestination\tGateway \tFlags\tRefCnt\tUse\tMetric\tMask\t\tMTU\tWindow\tIRTT
wlan0\t00000000\t010200C0\t0003\t0\t0\t600\t00000000\t0\t0\t0
eth0\t00000000\t010200C0\t0003\t0\t0\t100\t00000000\t0\t0\t0
eth1\t00000000\t010200C0\t0002\t0\t0\t1\t00000000\t0\t0\t0
eth0\t000200C0\t00000000\t0001\t0\t0\t100\t00FFFFFF\t0\t0\t0
"""

TRACE = """
import json, sys
seen = []
watched = ("socket.", "subprocess.", "os.exec", "os.fork", "os.posix_spawn", "os.system")
sys.addaudithook(lambda name, args: seen.append(name) if name.startswith(watched) else None)
from ballastd.links import own_addresses
found = own_addresses()
print(json.dumps([seen, found]))
"""


@pytest.mark.skipif(os.name != "posix", reason="POSIX")
def test_own_addresses_opens_no_socket_and_starts_no_program() -> None:
    done = subprocess.run(  # noqa: S603
        [sys.executable, "-c", TRACE], capture_output=True, text=True, timeout=30, check=True
    )
    seen, found = json.loads(done.stdout)
    assert seen == []
    assert not [address for address in found if address.startswith("127.")]


def test_the_default_route_comes_first_and_then_tailscale() -> None:
    routes = interfaces._default_routes(ROUTES)
    assert routes == {"wlan0": 600, "eth0": 100}
    listed = [
        ("docker0", "203.0.113.1"),
        ("eth1", "198.51.100.7"),
        ("tailscale0", TAILSCALE),
        ("wlan0", "192.0.2.9"),
        ("eth0", "192.0.2.8"),
        ("eth0", "192.0.2.8"),
        ("eth2", LINK_LOCAL),
        ("lo", "127.0.0.1"),
    ]
    assert interfaces.ranked(listed, routes) == [
        "192.0.2.8",
        "192.0.2.9",
        TAILSCALE,
        "198.51.100.7",
    ]


def test_without_a_route_table_the_network_cards_come_first() -> None:
    listed = [("utun3", TAILSCALE), ("bridge100", "192.0.2.1"), ("en0", "192.0.2.8")]
    assert interfaces.ranked(listed, {}) == ["192.0.2.8", TAILSCALE]


def test_a_failed_lookup_finds_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    def fail() -> list[tuple[str, str]]:
        raise OSError("no")

    monkeypatch.setattr(interfaces, "is_windows", lambda: False)
    monkeypatch.setattr(interfaces, "_listed", fail)
    assert interfaces.own_addresses() == []


def test_windows_asks_its_own_list(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(interfaces, "is_windows", lambda: True)
    monkeypatch.setattr(
        "socket.gethostbyname_ex", lambda name: (name, [], [TAILSCALE, "192.0.2.8"])
    )
    assert interfaces.own_addresses() == ["192.0.2.8", TAILSCALE]


def _tempt(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Asks FastAPI for an export in every way the environment can; returns what it looks up."""
    runtime = pytest.importorskip("fastapi.telemetry._runtime")
    looked_up: list[str] = []
    monkeypatch.setenv("FASTAPI_OTEL_AUTO_CONFIGURE", "true")
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", "http://192.0.2.1:4318")
    monkeypatch.setattr(runtime, "_export_endpoint", looked_up.append)
    return looked_up


async def _start_and_stop(app: FastAPI) -> list[str]:
    """As a server does it: the export would be set up in the middle of this."""
    orders = iter(["lifespan.startup", "lifespan.shutdown"])
    told: list[str] = []

    async def receive() -> dict[str, Any]:
        return {"type": next(orders)}

    async def send(message: MutableMapping[str, Any]) -> None:
        told.append(message["type"])

    await app({"type": "lifespan", "asgi": {"version": "3.0"}, "state": {}}, receive, send)
    return told


def test_the_web_library_would_export_if_left_alone(monkeypatch: pytest.MonkeyPatch) -> None:
    looked_up = _tempt(monkeypatch)
    asyncio.run(_start_and_stop(FastAPI()))
    assert looked_up == ["TRACES", "METRICS", "LOGS"]


@pytest.mark.parametrize("which", ["api", "mcp"])
def test_the_web_library_exports_nothing_whatever_the_environment_says(
    which: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    looked_up = _tempt(monkeypatch)
    if which == "api":
        app = create_app(ServerSettings(config=make_config(tmp_path), driver="fake"))
    else:
        app = create_mcp_app(cast("Any", None), AuthConfig())
    assert asyncio.run(_start_and_stop(app)) == [
        "lifespan.startup.complete",
        "lifespan.shutdown.complete",
    ]
    assert looked_up == []
    settings: Any = cast("Any", app)._telemetry
    assert not any(settings[part] for part in ("auto_configure", "tracing", "metrics", "logs"))


def test_profiles_show_no_home_folder(tmp_path: Path) -> None:
    config = make_config(tmp_path).model_dump(mode="json")
    argv = [f"{HOME}/bin/serve", "--model", f"{HOME}/m.gguf", "--port", "1"]
    config["workloads"][0]["launch"]["argv"] = argv
    app = create_app(ServerSettings(config=DaemonConfig.model_validate(config), driver="fake"))

    async def scenario() -> None:
        async with running(app) as client:
            answer = await client.request("GET", "/profiles")
        shown = next(p for p in answer.data if p["name"] == config["workloads"][0]["name"])
        assert shown["argv"] == ["~/bin/serve", "--model", "~/m.gguf", "--port", "1"]
        assert "ada" not in json.dumps(answer.data)

    asyncio.run(scenario())
