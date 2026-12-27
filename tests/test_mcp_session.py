"""The proxy's side of a stdio session: opening, replacing and doing without one."""

from __future__ import annotations

import asyncio
import signal
from collections.abc import Callable
from contextlib import ExitStack
from typing import Any

import pytest

from ballastd.api.schemas import ReserveRequest
from ballastd.client import ApiError, ApiResponse, BallastClient
from ballastd.mcp.backends import RemoteBackend
from ballastd.mcp.server import ToolFailure
from ballastd.mcp.session import Session, stdio_session

BODY = ReserveRequest(owner="a", bytes=1)


@pytest.fixture(autouse=True)
def boot(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("ballastd.mcp.session.local_boot_id", lambda: "here")


def test_a_host_that_cannot_name_itself_has_no_session(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr("ballastd.mcp.session.local_boot_id", lambda: None)
    daemon = Daemon()
    asyncio.run(_backend(daemon)[0].reserve_memory(BODY))
    assert daemon.calls == ["/reservations"]
    assert "TTL" in capsys.readouterr().err


@pytest.mark.parametrize("handler", [signal.SIG_IGN, signal.default_int_handler])
def test_an_ignored_interrupt_stays_ignored(handler: Any) -> None:
    before = signal.signal(signal.SIGINT, handler)
    try:
        with stdio_session(Daemon()):
            expected = signal.SIG_IGN if handler == signal.SIG_IGN else signal.SIG_DFL
            assert signal.getsignal(signal.SIGINT) == expected
        assert signal.getsignal(signal.SIGINT) == handler
    finally:
        signal.signal(signal.SIGINT, before)


def _error(status: int, code: str) -> ApiError:
    return ApiError(ApiResponse(status, {"error": {"code": code, "message": code}}))


class Daemon(BallastClient):
    """Answers ``/mcp/reservations`` for the newest key only."""

    def __init__(self, url: str = "http://127.0.0.1:1") -> None:
        super().__init__(url)
        self.opened: list[str] = []
        self.closed: list[str] = []
        self.calls: list[str] = []
        self.refusal: ApiError | None = None
        self.answer: Callable[[], Any] = lambda: {"ok": True}
        self.valid: str | None = None

    def open_stdio(self, resources: ExitStack, boot_id: str) -> str:
        if self.refusal is not None:
            raise self.refusal
        key = f"k{len(self.opened)}"
        self.opened.append(key)
        self.valid = key
        resources.callback(self.closed.append, key)
        return key

    def call(
        self, method: str, path: str, body: object = None, *, timeout: float | None = None
    ) -> Any:
        self.calls.append(path)
        if path == "/mcp/reservations":
            assert isinstance(body, dict)
            if body["session"] != self.valid:
                raise _error(409, "session_closed")
        return self.answer()


def _backend(daemon: Daemon) -> tuple[RemoteBackend, Session]:
    backend = RemoteBackend(daemon)
    backend.session = Session(daemon)
    return backend, backend.session


def test_a_session_that_the_daemon_forgot_is_replaced_once() -> None:
    async def scenario() -> None:
        daemon = Daemon()
        backend, session = _backend(daemon)
        await backend.reserve_memory(BODY)
        daemon.valid = None
        await asyncio.gather(*(backend.reserve_memory(BODY) for _ in range(5)))
        assert daemon.opened == ["k0", "k1"]
        assert daemon.closed == ["k0"]
        session.close()
        assert daemon.closed == ["k0", "k1"]
        with pytest.raises(ToolFailure, match="closed"):
            await backend.reserve_memory(BODY)
        assert "/reservations" not in daemon.calls

    asyncio.run(scenario())


def test_an_admission_with_an_unknown_end_is_never_repeated() -> None:
    async def scenario() -> None:
        daemon = Daemon()
        backend, _ = _backend(daemon)

        def lost() -> Any:
            raise _error(503, "admission_timeout")

        daemon.answer = lost
        with pytest.raises(ToolFailure):
            await backend.reserve_memory(BODY)
        assert daemon.calls == ["/mcp/reservations"]

    asyncio.run(scenario())


@pytest.mark.parametrize(
    ("url", "refusal"),
    [
        ("http://127.0.0.1:1", _error(404, "not_found")),
        ("http://127.0.0.1:1", _error(403, "loopback_only")),
        ("http://192.0.2.7:1", None),
    ],
)
def test_without_sessions_the_ttl_applies_and_that_is_said_once(
    url: str, refusal: ApiError | None, capsys: pytest.CaptureFixture[str]
) -> None:
    async def scenario() -> None:
        daemon = Daemon(url)
        daemon.refusal = refusal
        backend, _ = _backend(daemon)
        await backend.reserve_memory(BODY)
        await backend.reserve_memory(BODY)
        assert daemon.calls == ["/reservations"] * 2
        assert daemon.opened == []

    asyncio.run(scenario())
    said = capsys.readouterr()
    assert said.out == ""
    assert said.err.count("TTL") == 1


@pytest.mark.parametrize("code", ["forbidden", "unauthorized"])
def test_a_refused_token_is_no_unreachable_daemon(code: str) -> None:
    async def scenario() -> None:
        daemon = Daemon()
        daemon.refusal = _error(403, code)
        backend, _ = _backend(daemon)
        with pytest.raises(ToolFailure) as failed:
            await backend.reserve_memory(BODY)
        assert failed.value.code == code
        assert daemon.calls == []

    asyncio.run(scenario())
