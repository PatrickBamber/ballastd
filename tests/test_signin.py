"""Signing a browser in from the tray (``/sign-in``), through the app."""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

import pytest

from ballastd.api import server, signin
from ballastd.api.auth import AuthConfig, Scope
from ballastd.api.signin import SignIns
from tests.asgi import AsgiClient, Resp
from tests.test_api import MUTATE, READ, run_app

TOKENS = AuthConfig.from_tokens(read=[READ], mutate=[MUTATE])


def run(tmp_path: Path, scenario: Callable[[AsgiClient], Awaitable[None]]) -> None:
    run_app(tmp_path, scenario, auth=TOKENS)


async def begin(c: AsgiClient, token: str = MUTATE) -> str:
    found = await c.request("POST", "/sign-in", token=token)
    assert found.status == 201, found.data
    return str(found.data["id"])


async def claim(c: AsgiClient, key: str) -> dict[str, Any]:
    found = await c.request("POST", "/sign-in/claim", {"id": key})
    assert found.status == 200, found.data
    assert found.headers["cache-control"] == "no-store"
    return dict(found.data)


async def approve(c: AsgiClient, key: str, number: str, token: str = MUTATE) -> Resp:
    return await c.request("POST", f"/sign-in/{key}/approve", {"number": number}, token=token)


async def redeem(c: AsgiClient, key: str, secret: str) -> Resp:
    return await c.request("POST", "/sign-in/redeem", {"id": key, "secret": secret})


async def session(c: AsgiClient, token: str = MUTATE) -> str:
    key = await begin(c, token)
    page = await claim(c, key)
    assert (await approve(c, key, page["number"], token)).status == 200
    found = await redeem(c, key, page["secret"])
    assert found.status == 200, found.data
    return str(found.data["token"])


def refused(found: Resp) -> str:
    assert (found.status, found.data["error"]["code"]) == (409, "sign_in_refused"), found.data
    return str(found.data["error"]["message"])


def test_the_whole_sign_in_gives_a_session_of_its_own(tmp_path: Path) -> None:
    async def scenario(c: AsgiClient) -> None:
        key = await begin(c)
        looked = await c.request("GET", f"/sign-in/{key}", token=MUTATE)
        assert looked.data == {"number": None}
        page = await claim(c, key)
        looked = await c.request("GET", f"/sign-in/{key}", token=MUTATE)
        assert looked.data == {"number": page["number"]}
        waiting = await redeem(c, key, page["secret"])
        assert (waiting.status, waiting.data) == (202, {"state": "waiting"})
        assert (await approve(c, key, page["number"])).status == 200
        done = await redeem(c, key, page["secret"])
        assert done.status == 200
        assert done.headers["cache-control"] == "no-store"
        token = done.data["token"]
        assert token not in (MUTATE, READ, page["secret"], key)
        assert (await c.request("GET", "/status", token=token)).status == 200
        assert (await c.request("POST", "/drain", {}, token=token)).status == 200
        refused(await redeem(c, key, page["secret"]))

    run(tmp_path, scenario)


def test_only_the_first_page_can_claim(tmp_path: Path) -> None:
    async def scenario(c: AsgiClient) -> None:
        key = await begin(c)
        await claim(c, key)
        assert "another page" in refused(await c.request("POST", "/sign-in/claim", {"id": key}))

    run(tmp_path, scenario)


def test_a_wrong_number_or_secret_gets_nothing(tmp_path: Path) -> None:
    async def scenario(c: AsgiClient) -> None:
        key = await begin(c)
        refused(await approve(c, key, "000000"))
        page = await claim(c, key)
        other = f"{(int(page['number']) + 1) % 1_000_000:06d}"
        refused(await approve(c, key, other))
        assert (await redeem(c, key, page["secret"])).status == 202
        assert (await approve(c, key, page["number"])).status == 200
        refused(await redeem(c, key, "w" * 43))
        assert (await redeem(c, key, page["secret"])).status == 200

    run(tmp_path, scenario)


def test_a_refused_sign_in_is_over(tmp_path: Path) -> None:
    async def scenario(c: AsgiClient) -> None:
        key = await begin(c)
        page = await claim(c, key)
        assert (await c.request("DELETE", f"/sign-in/{key}", token=MUTATE)).status == 200
        refused(await approve(c, key, page["number"]))
        assert "expired" in refused(await redeem(c, key, page["secret"]))

    run(tmp_path, scenario)


def test_an_approver_with_fewer_rights_cannot_approve(tmp_path: Path) -> None:
    async def scenario(c: AsgiClient) -> None:
        key = await begin(c, MUTATE)
        page = await claim(c, key)
        refused(await approve(c, key, page["number"], READ))
        assert (await redeem(c, key, page["secret"])).status == 202

    run(tmp_path, scenario)


def test_a_read_token_can_neither_look_at_nor_refuse_a_control_sign_in(tmp_path: Path) -> None:
    async def scenario(c: AsgiClient) -> None:
        key = await begin(c, MUTATE)
        page = await claim(c, key)
        refused(await c.request("GET", f"/sign-in/{key}", token=READ))
        refused(await c.request("DELETE", f"/sign-in/{key}", token=READ))
        assert (await approve(c, key, page["number"])).status == 200
        assert (await redeem(c, key, page["secret"])).status == 200

    run(tmp_path, scenario)


def test_a_read_token_cannot_use_up_the_places_of_a_control_token(tmp_path: Path) -> None:
    async def scenario(c: AsgiClient) -> None:
        for _ in range(16):
            await begin(c, READ)
        assert "too many" in refused(await c.request("POST", "/sign-in", token=READ))
        await begin(c, MUTATE)

    run(tmp_path, scenario)


def test_a_read_token_signs_in_a_browser_that_only_reads(tmp_path: Path) -> None:
    async def scenario(c: AsgiClient) -> None:
        token = await session(c, READ)
        assert (await c.request("GET", "/status", token=token)).status == 200
        denied = await c.request("POST", "/drain", {}, token=token)
        assert denied.status == 403

    run(tmp_path, scenario)


def test_a_session_can_neither_sign_in_another_nor_approve(tmp_path: Path) -> None:
    async def scenario(c: AsgiClient) -> None:
        token = await session(c)
        refused(await c.request("POST", "/sign-in", token=token))
        key = await begin(c)
        page = await claim(c, key)
        refused(await approve(c, key, page["number"], token))
        refused(await c.request("GET", f"/sign-in/{key}", token=token))
        refused(await c.request("DELETE", f"/sign-in/{key}", token=token))
        assert (await redeem(c, key, page["secret"])).status == 202

    run(tmp_path, scenario)


def test_ending_a_session_ends_that_one_only(tmp_path: Path) -> None:
    async def scenario(c: AsgiClient) -> None:
        one, two = await session(c), await session(c)
        assert (await c.request("POST", "/sign-in/end", token=one)).status == 200
        assert (await c.request("GET", "/status", token=one)).status == 401
        assert (await c.request("GET", "/status", token=two)).status == 200
        assert (await c.request("POST", "/sign-in/end", token=MUTATE)).status == 200
        assert (await c.request("GET", "/status", token=MUTATE)).status == 200

    run(tmp_path, scenario)


def test_sessions_that_only_read_never_end_one_with_control() -> None:
    signins = SignIns()

    def session(*scopes: Scope) -> str:
        key = signins.begin(frozenset(scopes))
        number, secret = signins.claim(key)
        signins.approve(key, number, frozenset(scopes))
        made = signins.redeem(key, secret)
        assert made is not None
        return made[0]

    control = session(Scope.READ, Scope.MUTATE)
    first, *_, last = [session(Scope.READ) for _ in range(65)]
    assert signins.scopes_for(control) == frozenset({Scope.READ, Scope.MUTATE})
    assert signins.scopes_for(first) is None
    assert signins.scopes_for(last) == frozenset({Scope.READ})


def test_sign_ins_and_sessions_expire(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    now = [0.0]
    monkeypatch.setattr(server, "SignIns", lambda: signin.SignIns(lambda: now[0]))

    async def scenario(c: AsgiClient) -> None:
        key = await begin(c)
        now[0] += signin.WAIT_S
        assert "expired" in refused(await c.request("POST", "/sign-in/claim", {"id": key}))
        token = await session(c)
        now[0] += signin.SESSION_S - 1
        assert (await c.request("GET", "/status", token=token)).status == 200
        now[0] += 1
        assert (await c.request("GET", "/status", token=token)).status == 401

    run(tmp_path, scenario)


def test_sign_ins_under_way_are_limited(tmp_path: Path) -> None:
    async def scenario(c: AsgiClient) -> None:
        for _ in range(16):
            await begin(c)
        assert "too many" in refused(await c.request("POST", "/sign-in", token=MUTATE))

    run(tmp_path, scenario)


@pytest.mark.parametrize("path", ["/sign-in/claim", "/sign-in/redeem"])
@pytest.mark.parametrize(
    "raw",
    [
        b"",
        b"{",
        b"[]",
        b"\xff" * 20,
        b"[" * 1000,
        b'{"id": 1}',
        b'{"id": "short"}',
        b'{"id": "' + b"i" * 20 + b'", "more": 1}',
        b'{"id": "' + b"i" * 2000 + b'"}',
        b'{"id": "' + b"\\ud800" * 8 + b'", "secret": "' + b"s" * 20 + b'"}',
        b" " * 100_000,
    ],
)
def test_odd_bodies_from_anybody_are_refused(tmp_path: Path, path: str, raw: bytes) -> None:
    async def scenario(c: AsgiClient) -> None:
        refused(await c.request("POST", path, raw=raw))

    run(tmp_path, scenario)


def test_the_open_paths_open_nothing_else(tmp_path: Path) -> None:
    async def scenario(c: AsgiClient) -> None:
        key = await begin(c)
        for method, path in (
            ("POST", "/sign-in"),
            ("GET", f"/sign-in/{key}"),
            ("POST", f"/sign-in/{key}/approve"),
            ("DELETE", f"/sign-in/{key}"),
            ("POST", "/sign-in/end"),
            ("POST", "/sign-in/claim/approve"),
            ("POST", "/sign-in/claim/"),
            ("GET", "/status"),
        ):
            assert (await c.request(method, path, {})).status == 401, path
        for path in ("/sign-in/claim", "/sign-in/redeem"):
            refused(await c.request("GET", path))
            refused(await c.request("DELETE", path))

    run(tmp_path, scenario)


def test_without_tokens_there_is_nothing_to_sign_in_with(tmp_path: Path) -> None:
    async def scenario(c: AsgiClient) -> None:
        refused(await c.request("POST", "/sign-in"))

    run_app(tmp_path, scenario)


def test_a_foreign_page_cannot_claim(tmp_path: Path) -> None:
    async def scenario(c: AsgiClient) -> None:
        key = await begin(c)
        foreign = await c.request(
            "POST", "/sign-in/claim", {"id": key}, headers={"origin": "https://evil.example"}
        )
        assert (foreign.status, foreign.data["error"]["code"]) == (403, "forbidden")
        await claim(c, key)

    run(tmp_path, scenario)


def test_no_secret_reaches_a_log(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    secrets: list[str] = []

    async def scenario(c: AsgiClient) -> None:
        key = await begin(c)
        page = await claim(c, key)
        refused(await redeem(c, key, "w" * 43))
        assert (await approve(c, key, page["number"])).status == 200
        token = (await redeem(c, key, page["secret"])).data["token"]
        assert (await c.request("POST", "/sign-in/end", token=token)).status == 200
        secrets.extend([MUTATE, page["secret"], token, "w" * 43])

    caplog.set_level(logging.DEBUG)
    run(tmp_path, scenario)
    assert secrets
    assert not [s for s in secrets if s in caplog.text]
