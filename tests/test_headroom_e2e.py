"""Live headroom through real daemon, CLI and MCP processes on Windows and Linux."""

from __future__ import annotations

import json
import subprocess
import sys
import time
from collections.abc import Iterator, Mapping
from pathlib import Path
from typing import Any

import pytest

from ballastd import hostos
from ballastd.probes.windows_memory import WindowsMemoryProbe
from tests.test_e2e_cross_platform import (
    BALLAST_CMD,
    MUTATE_TOKEN,
    READ_TOKEN,
    CrossPlatformDaemon,
    _ballast,
    _clean_env,
    _raw_http,
    _write_daemon_config,
)

MIB = 2**20
GIB = 2**30
TOOL = "get_headroom_recommendation"

pytestmark = pytest.mark.skipif(
    not (sys.platform == "win32" or sys.platform.startswith("linux")),
    reason="end-to-end runs need Windows or Linux",
)


@pytest.fixture
def daemon(tmp_path: Path) -> Iterator[CrossPlatformDaemon]:
    config = _write_daemon_config(
        tmp_path, driver="fake", workloads=[], capacity="12GiB", floor="1GiB"
    )
    found = CrossPlatformDaemon(
        tmp_path,
        config,
        driver="fake",
        env={"BALLASTD_READ_TOKEN": READ_TOKEN, "BALLASTD_MUTATE_TOKEN": MUTATE_TOKEN},
    )
    try:
        found.start()
        yield found
    finally:
        found.stop()


def over_http(daemon: CrossPlatformDaemon) -> dict[str, Any]:
    code, raw = _raw_http(
        f"{daemon.url}/headroom",
        "GET",
        headers={"Authorization": f"Bearer {READ_TOKEN}"},
        timeout=30.0,
    )
    assert code == 200, raw
    data: dict[str, Any] = json.loads(raw)
    return data


def over_cli(daemon: CrossPlatformDaemon) -> dict[str, Any]:
    done = _ballast("headroom", "--json", "--url", daemon.url, env={"BALLAST_TOKEN": READ_TOKEN})
    assert done.returncode == 0, done.stderr
    data: dict[str, Any] = json.loads(done.stdout)
    return data


def over_mcp(daemon: CrossPlatformDaemon) -> dict[str, Any]:
    messages = [
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {"protocolVersion": "2025-06-18", "capabilities": {}},
        },
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/call",
            "params": {"name": TOOL, "arguments": {}},
        },
    ]
    done = subprocess.run(  # noqa: S603
        [*BALLAST_CMD, "mcp", "--transport", "stdio", "--url", daemon.url],
        input="".join(json.dumps(m) + "\n" for m in messages),
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=90,
        env=_clean_env({"BALLAST_TOKEN": READ_TOKEN}),
        check=False,
    )
    assert done.returncode == 0, done.stderr
    replies = {r["id"]: r for r in map(json.loads, done.stdout.splitlines())}
    result = replies[2]["result"]
    assert not result.get("isError"), result
    data: dict[str, Any] = result["structuredContent"]
    return data


def timeless(found: Mapping[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in found.items() if k != "observed_age_s"}


def agreed(daemon: CrossPlatformDaemon) -> dict[str, Any]:
    first = over_http(daemon)
    assert timeless(over_cli(daemon)) == timeless(first)
    assert timeless(over_mcp(daemon)) == timeless(first)
    return first


def test_all_three_surfaces_agree_and_follow_reservations(daemon: CrossPlatformDaemon) -> None:
    def expect(recommended: int, active: int) -> None:
        found = agreed(daemon)
        assert found["recommended_additional_workers"] == recommended, found
        assert found["active_workers"] == active
        assert found["safe_total_concurrency"] == active + recommended
        assert found["scale_action"] == "scale_up"

    api = daemon.client(MUTATE_TOKEN)

    def reserve(size: str) -> str:
        made = api.call("POST", "/reservations", {"size": size, "owner": "e2e", "ttl_s": 600})
        name: str = made["reservation"]["reservation_id"]
        return name

    expect(10, 0)
    first = reserve("2GiB")
    expect(8, 1)
    second = reserve("1536MiB")
    expect(6, 2)
    api.call("DELETE", f"/reservations/{second}", {"owner": "e2e"})
    expect(8, 1)
    api.call("DELETE", f"/reservations/{first}", {"owner": "e2e"})
    expect(10, 0)


def test_without_a_good_token_there_is_no_answer(daemon: CrossPlatformDaemon) -> None:
    for headers in ({}, {"Authorization": "Bearer wrong-token-0000000000"}):
        code, raw = _raw_http(f"{daemon.url}/headroom", "GET", headers=headers, timeout=30.0)
        assert code == 401, raw
        assert b"recommended_additional_workers" not in raw


@pytest.mark.skipif(sys.platform != "win32", reason="the real Windows process driver")
def test_the_real_memory_probe_agrees_with_status(tmp_path: Path) -> None:
    if hostos.is_packaged_windows_python():
        pytest.skip("Microsoft Store Python cannot run the Windows process driver")
    total = WindowsMemoryProbe().read_meminfo().mem_total
    config = _write_daemon_config(
        tmp_path,
        driver="process",
        workloads=[],
        capacity=f"{total // MIB}MiB",
        floor="0B",
    )
    daemon = CrossPlatformDaemon(tmp_path, config, driver="process")
    slack = 2048
    try:
        daemon.start()
        api = daemon.client()

        def usable_mib() -> int:
            status = api.call("GET", "/status")
            rooms = [status["pools"][0]["admissible_bytes"]]
            commit = status["commit"]
            assert commit is not None
            if commit["enforced"]:
                rooms.append(commit["admissible_bytes"])
            return max(0, int(min(rooms)) - GIB) // MIB

        time.sleep(1.0)
        before = usable_mib()
        found = api.call("GET", "/headroom")
        after = usable_mib()
    finally:
        daemon.stop()
    available = found["available_headroom_mib"]
    assert min(before, after) - slack <= available <= max(before, after) + slack, found
    assert available <= total // MIB
    assert found["pool"] == "unified"
    assert found["active_workers"] == 0
    assert found["shortfall_mib"] == 0
    count = found["recommended_additional_workers"]
    assert count == min(available // 1024, 16)
    assert found["safe_total_concurrency"] == count
    assert found["scale_action"] == ("scale_up" if count else "hold")
    assert found["limiting_factor"] in ("memory", "commit_limit", "max_slots_cap")
