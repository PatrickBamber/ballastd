"""Signing a phone in with a QR code (``/phone-pairing``), through the app."""

from __future__ import annotations

import asyncio
import json
import logging
import re
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

import pytest

from ballastd.api import phone, server, signin
from ballastd.api.auth import AuthConfig, Scope
from ballastd.api.phone import PhoneAddress, phone_addresses
from ballastd.api.runtime import ServerSettings
from ballastd.api.server import create_app
from ballastd.api.signin import SignInRefused, SignIns, TooManyAttempts
from tests.asgi import AsgiClient, Resp, running
from tests.test_api import MUTATE, READ, make_config
from tests.test_signin import TOKENS, approve, claim, redeem, refused, session

LAN = "192.0.2.10"
SHARED = f"100.{64}.0.7"
CONTROL = frozenset({Scope.READ, Scope.MUTATE})
LOOK = frozenset({Scope.READ})


@pytest.fixture
def now(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    clock = [0.0]
    monkeypatch.setattr(server, "SignIns", lambda: SignIns(lambda: clock[0]))
    return clock


@pytest.fixture(autouse=True)
def addresses(monkeypatch: pytest.MonkeyPatch) -> None:
    def found(bound: str) -> list[PhoneAddress]:
        return phone_addresses(bound, lambda: [LAN, SHARED], lambda: False)

    monkeypatch.setattr(phone, "phone_addresses", found)


def run(
    tmp_path: Path,
    scenario: Callable[[AsgiClient], Awaitable[None]],
    *,
    host: str = "0.0.0.0",
    auth: AuthConfig = TOKENS,
    port: int = 7433,
) -> None:
    settings = ServerSettings(
        config=make_config(tmp_path), driver="fake", auth=auth, host=host, port=port
    )

    async def main() -> None:
        async with running(create_app(settings)) as client:
            await scenario(client)

    asyncio.run(main())


async def ask(c: AsgiClient, token: str | None, access: str = "control") -> Resp:
    return await c.request("POST", "/phone-pairing", {"access": access}, token=token)


async def begin(c: AsgiClient, token: str, access: str = "control") -> str:
    found = await ask(c, token, access)
    assert found.status == 201, found.data
    assert found.headers["cache-control"] == "no-store"
    return str(found.data["id"])


async def state(c: AsgiClient, key: str, token: str) -> str:
    found = await c.request("GET", f"/phone-pairing/{key}", token=token)
    assert found.status == 200, found.data
    return str(found.data["state"])


async def asking(c: AsgiClient, token: str = MUTATE) -> Any:
    found = await c.request("GET", "/phone-pairing", token=token)
    assert found.status == 200, found.data
    return found.data


def test_a_phone_is_signed_in_once_the_tray_agrees(tmp_path: Path) -> None:
    async def scenario(c: AsgiClient) -> None:
        dashboard = await session(c)
        assert await asking(c) == {"waiting": [], "pending": False}
        key = await begin(c, dashboard)
        assert await state(c, key, dashboard) == "waiting"
        assert await asking(c) == {"waiting": [], "pending": True}
        page = await claim(c, key)
        assert await state(c, key, dashboard) == "claimed"
        one = {"id": key, "number": page["number"], "access": "control"}
        assert await asking(c) == {"waiting": [one], "pending": True}
        assert (await redeem(c, key, page["secret"])).status == 202
        assert (await approve(c, key, page["number"])).status == 200
        assert await state(c, key, dashboard) == "approved"
        assert await asking(c) == {"waiting": [], "pending": False}
        done = await redeem(c, key, page["secret"])
        assert (done.status, done.headers["cache-control"]) == (200, "no-store")
        assert await state(c, key, dashboard) == "paired"
        token = done.data["token"]
        assert token not in (MUTATE, READ, dashboard, page["secret"], key)
        assert (await c.request("GET", "/status", token=token)).status == 200
        assert (await c.request("POST", "/drain", {}, token=token)).status == 200
        refused(await redeem(c, key, page["secret"]))
        refused(await c.request("POST", "/sign-in/claim", {"id": key}))
        refused(await approve(c, key, page["number"]))

    run(tmp_path, scenario)


def test_the_code_holds_an_address_and_the_id_and_nothing_else(tmp_path: Path) -> None:
    async def scenario(c: AsgiClient) -> None:
        dashboard = await session(c)
        found = (await ask(c, dashboard)).data
        key = found["id"]
        assert re.fullmatch("[A-Za-z0-9_-]{24}", key)
        assert found == {
            "id": key,
            "access": "control",
            "expires_in_s": 120.0,
            "addresses": [
                {"url": f"http://{SHARED}:7433/ui#pair={key}", "network": "tailscale"},
                {"url": f"http://{LAN}:7433/ui#pair={key}", "network": "local"},
            ],
        }
        page = await claim(c, key)
        for secret in (MUTATE, READ, dashboard, page["secret"], page["number"]):
            assert secret not in json.dumps(found)
        served = await c.request("GET", "/ui", headers={"user-agent": "Phone Mobile"})
        assert served.status == 200
        for secret in (MUTATE, READ, dashboard, key):
            assert secret.encode() not in served.body

    run(tmp_path, scenario)


def test_the_host_header_never_decides_the_address(tmp_path: Path) -> None:
    async def scenario(c: AsgiClient) -> None:
        found = await c.request(
            "POST",
            "/phone-pairing",
            {"access": "read"},
            token=MUTATE,
            headers={"host": "evil.example", "x-forwarded-host": "evil.example"},
        )
        assert found.status == 201
        assert b"evil" not in found.body

    run(tmp_path, scenario)


@pytest.mark.parametrize("host", ["127.0.0.1", "::1", "localhost"])
def test_on_loopback_there_is_no_code(tmp_path: Path, host: str) -> None:
    async def scenario(c: AsgiClient) -> None:
        found = await ask(c, MUTATE)
        assert (found.status, found.data["error"]["code"]) == (409, "phone_unreachable")
        assert await asking(c) == {"waiting": [], "pending": False}

    run(tmp_path, scenario, host=host)


def test_without_tokens_there_is_no_code(tmp_path: Path) -> None:
    async def scenario(c: AsgiClient) -> None:
        assert (await ask(c, None)).data["error"]["code"] == "phone_unreachable"
        refused(await c.request("GET", "/phone-pairing"))

    run(tmp_path, scenario, host="127.0.0.1", auth=AuthConfig())


def test_a_name_and_port_0_are_settled_by_the_socket(tmp_path: Path) -> None:
    async def scenario(c: AsgiClient) -> None:
        c.server = (LAN, 7500)
        (place,) = (await ask(c, MUTATE)).data["addresses"]
        assert place["url"].startswith(f"http://{LAN}:7500/ui#pair=")
        c.server = ("127.0.0.1", 7500)
        assert (await ask(c, MUTATE)).data["error"]["code"] == "phone_unreachable"

    run(tmp_path, scenario, host="box.example", port=0)


@pytest.mark.parametrize(
    ("bound", "dual", "expected"),
    [
        ("0.0.0.0", False, [(SHARED, "tailscale"), (LAN, "local")]),
        ("::", True, [(SHARED, "tailscale"), (LAN, "local")]),
        ("::", False, []),
        (LAN, False, [(LAN, "local")]),
        (SHARED, False, [(SHARED, "tailscale")]),
        ("8.8.8.8", False, [("8.8.8.8", "local")]),
        ("[2001:db8::1]", False, [("2001:db8::1", "local")]),
        (f"::ffff:{LAN}", False, [(LAN, "local")]),
        ("::ffff:127.0.0.1", False, []),
        ("127.8.9.1", False, []),
        ("::1", False, []),
        (f"{'fe80'}::1%eth0", False, []),
        ("localhost", False, []),
        ("", False, []),
    ],
)
def test_the_addresses_follow_from_how_the_daemon_listens(
    bound: str, dual: bool, expected: list[tuple[str, str]]
) -> None:
    own = [LAN, "8.8.8.8", SHARED, "127.0.0.1"]
    assert phone_addresses(bound, lambda: own, lambda: dual) == expected


def test_an_address_of_ipv6_is_in_brackets() -> None:
    url = PhoneAddress("2001:db8::1", "local").url(7433, "k")
    assert url == "http://[2001:db8::1]:7433/ui#pair=k"


def test_a_read_only_caller_gives_a_phone_no_control(tmp_path: Path) -> None:
    async def scenario(c: AsgiClient) -> None:
        for token in (READ, await session(c, READ)):
            denied = await ask(c, token)
            assert (denied.status, denied.data["error"]["code"]) == (403, "forbidden")
            assert (await asking(c))["pending"] is False
            key = await begin(c, token, "read")
            page = await claim(c, key)
            assert (await approve(c, key, page["number"], READ)).status == 200
            given = (await redeem(c, key, page["secret"])).data["token"]
            assert (await c.request("GET", "/status", token=given)).status == 200
            assert (await c.request("POST", "/drain", {}, token=given)).status == 403
            assert (await ask(c, given)).status == 403

    run(tmp_path, scenario)


def test_control_can_be_given_away_as_read_only(tmp_path: Path) -> None:
    async def scenario(c: AsgiClient) -> None:
        key = await begin(c, MUTATE, "read")
        page = await claim(c, key)
        assert (await asking(c, READ))["waiting"][0]["access"] == "read"
        assert (await approve(c, key, page["number"])).status == 200
        given = (await redeem(c, key, page["secret"])).data["token"]
        assert (await c.request("POST", "/drain", {}, token=given)).status == 403

    run(tmp_path, scenario)


def test_a_session_can_begin_but_neither_see_the_number_nor_approve(tmp_path: Path) -> None:
    async def scenario(c: AsgiClient) -> None:
        dashboard = await session(c)
        key = await begin(c, dashboard)
        page = await claim(c, key)
        looked = await c.request("GET", f"/phone-pairing/{key}", token=dashboard)
        assert looked.data.keys() == {"state", "expires_in_s"}
        refused(await c.request("GET", "/phone-pairing", token=dashboard))
        refused(await c.request("GET", f"/sign-in/{key}", token=dashboard))
        refused(await approve(c, key, page["number"], dashboard))
        assert (await redeem(c, key, page["secret"])).status == 202

    run(tmp_path, scenario)


def test_a_read_token_neither_sees_nor_approves_a_phone_with_control(tmp_path: Path) -> None:
    async def scenario(c: AsgiClient) -> None:
        key = await begin(c, MUTATE)
        page = await claim(c, key)
        assert await asking(c, READ) == {"waiting": [], "pending": False}
        refused(await approve(c, key, page["number"], READ))
        refused(await c.request("DELETE", f"/sign-in/{key}", token=READ))
        assert (await redeem(c, key, page["secret"])).status == 202

    run(tmp_path, scenario)


def test_only_the_first_phone_claims_and_only_its_number_and_secret_count(tmp_path: Path) -> None:
    async def scenario(c: AsgiClient) -> None:
        key = await begin(c, MUTATE)
        refused(await approve(c, key, "000000"))
        both = await asyncio.gather(
            *(c.request("POST", "/sign-in/claim", {"id": key}) for _ in range(5))
        )
        (page,) = [found.data for found in both if found.status == 200]
        assert [found.status for found in both].count(409) == 4
        other = f"{(int(page['number']) + 1) % 1_000_000:06d}"
        refused(await approve(c, key, other))
        assert (await approve(c, key, page["number"])).status == 200
        refused(await redeem(c, key, "w" * 43))
        ends = await asyncio.gather(*(redeem(c, key, page["secret"]) for _ in range(5)))
        assert sorted(found.status for found in ends) == [200, 409, 409, 409, 409]

    run(tmp_path, scenario)


def test_only_who_made_a_code_sees_or_withdraws_it(tmp_path: Path) -> None:
    async def scenario(c: AsgiClient) -> None:
        one, two = await session(c), await session(c)
        key = await begin(c, one)
        page = await claim(c, key)
        for method in ("GET", "DELETE"):
            refused(await c.request(method, f"/phone-pairing/{key}", token=two))
        signed = str((await c.request("POST", "/sign-in", token=MUTATE)).data["id"])
        refused(await c.request("DELETE", f"/phone-pairing/{signed}", token=MUTATE))
        gone = await c.request("DELETE", f"/phone-pairing/{key}", token=one)
        assert gone.status == 200
        refused(await approve(c, key, page["number"]))
        refused(await redeem(c, key, page["secret"]))

    run(tmp_path, scenario)


def test_a_new_code_replaces_the_one_before_and_the_end_of_a_session_ends_its_code(
    tmp_path: Path,
) -> None:
    async def scenario(c: AsgiClient) -> None:
        dashboard = await session(c)
        old, new = await begin(c, dashboard), await begin(c, dashboard, "read")
        refused(await c.request("POST", "/sign-in/claim", {"id": old}))
        await claim(c, new)
        assert (await c.request("POST", "/sign-in/end", token=dashboard)).status == 200
        assert await asking(c) == {"waiting": [], "pending": False}

    run(tmp_path, scenario)


@pytest.mark.parametrize("step", ["claim", "approve", "redeem"])
def test_a_code_ends_after_two_minutes_whatever_was_done(
    tmp_path: Path, now: list[float], step: str
) -> None:
    async def scenario(c: AsgiClient) -> None:
        key = await begin(c, MUTATE)
        page = {"number": "123456", "secret": "s" * 43}
        if step != "claim":
            now[0] += signin.WAIT_S - 1
            page = await claim(c, key)
        if step == "redeem":
            assert (await approve(c, key, page["number"])).status == 200
        now[0] += signin.WAIT_S if step == "claim" else 1
        assert "expired" in refused(await c.request("POST", "/sign-in/claim", {"id": key}))
        assert "expired" in refused(await approve(c, key, page["number"]))
        assert "expired" in refused(await redeem(c, key, page["secret"]))
        refused(await c.request("GET", f"/phone-pairing/{key}", token=MUTATE))
        assert await asking(c) == {"waiting": [], "pending": False}

    run(tmp_path, scenario)


def test_making_codes_is_limited_for_each_caller(tmp_path: Path, now: list[float]) -> None:
    async def scenario(c: AsgiClient) -> None:
        for _ in range(20):
            await begin(c, READ, "read")
        assert (await ask(c, READ, "read")).status == 429
        await begin(c, MUTATE)
        now[0] += 60
        await begin(c, READ, "read")

    run(tmp_path, scenario)


@pytest.mark.parametrize("path", ["/sign-in/claim", "/sign-in/redeem"])
def test_guessing_is_limited_for_each_address(tmp_path: Path, now: list[float], path: str) -> None:
    async def scenario(c: AsgiClient) -> None:
        guess = {"id": "g" * 24, **({"secret": "s" * 43} if "redeem" in path else {})}
        c.peer = (LAN, 1)
        for n in range(30):
            refused(await c.request("POST", path, guess, headers={"x-forwarded-for": f"{n}"}))
        key = await begin(c, MUTATE)
        blocked = await c.request("POST", "/sign-in/claim", {"id": key})
        assert (blocked.status, blocked.data["error"]["code"]) == (429, "too_many_attempts")
        c.peer = ("127.0.0.1", 1)
        await claim(c, key)
        c.peer = (LAN, 1)
        now[0] += 60
        refused(await c.request("POST", path, guess))

    run(tmp_path, scenario)


def test_waiting_for_the_answer_is_no_failed_attempt(tmp_path: Path) -> None:
    async def scenario(c: AsgiClient) -> None:
        key = await begin(c, MUTATE)
        page = await claim(c, key)
        for _ in range(100):
            assert (await redeem(c, key, page["secret"])).status == 202

    run(tmp_path, scenario)


def test_one_network_of_ipv6_is_one_address(tmp_path: Path) -> None:
    async def scenario(c: AsgiClient) -> None:
        for n in range(30):
            c.peer = (f"2001:db8::{n + 1:x}", 1)
            refused(await c.request("POST", "/sign-in/claim", {"id": "g" * 24}))
        found = await c.request("POST", "/sign-in/claim", {"id": "g" * 24})
        assert found.status == 429

    run(tmp_path, scenario)


def test_codes_and_counters_are_bounded_and_forgotten() -> None:
    now = [0.0]
    signins = SignIns(lambda: now[0])
    for n in range(8):
        signins.begin_phone(LOOK, f"reader {n}")
    with pytest.raises(SignInRefused, match="too many"):
        signins.begin_phone(LOOK, "one more")
    signins.begin_phone(CONTROL, "control")
    signins.begin(CONTROL)
    for n in range(3000):
        with pytest.raises(SignInRefused), signins.attempt(str(n)):
            raise SignInRefused("no")
    assert len(signins._failed._seen) == 1024
    now[0] += signin.WAIT_S
    assert signins.phones(CONTROL) == ([], False)
    assert signins._waiting == {}
    signins.begin_phone(LOOK, "one more")


def test_the_limit_holds_until_its_window_ends() -> None:
    now = [0.0]
    signins = SignIns(lambda: now[0])
    for _ in range(30):
        with pytest.raises(SignInRefused), signins.attempt("a"):
            raise SignInRefused("no")
    now[0] = 59.9
    with pytest.raises(TooManyAttempts), signins.attempt("a"):
        pass
    now[0] = 60
    with signins.attempt("a"):
        pass


def test_a_phone_signs_in_at_the_address_it_opened_and_no_other_page_can(tmp_path: Path) -> None:
    async def scenario(c: AsgiClient) -> None:
        key = await begin(c, MUTATE)
        here = {"host": f"{LAN}:7433", "origin": f"http://{LAN}:7433"}
        for origin in ("https://evil.example", f"http://{LAN}:7434", "null"):
            foreign = {**here, "origin": origin}
            found = await c.request("POST", "/sign-in/claim", {"id": key}, headers=foreign)
            assert found.status == 403, origin
        assert await state(c, key, MUTATE) == "waiting"
        page = await c.request("POST", "/sign-in/claim", {"id": key}, headers=here)
        assert page.status == 200, page.data
        assert (await approve(c, key, page.data["number"])).status == 200
        proof = {"id": key, "secret": page.data["secret"]}
        foreign = {**here, "origin": "https://evil.example"}
        assert (await c.request("POST", "/sign-in/redeem", proof, headers=foreign)).status == 403
        done = await c.request("POST", "/sign-in/redeem", proof, headers=here)
        assert done.status == 200
        token = done.data["token"]
        assert (await c.request("POST", "/drain", {}, token=token, headers=here)).status == 200

    run(tmp_path, scenario)


def test_nobody_without_a_token_gets_near_it(tmp_path: Path) -> None:
    async def scenario(c: AsgiClient) -> None:
        key = await begin(c, MUTATE)
        for token in (None, "w" * 24):
            for method, path in (
                ("POST", "/phone-pairing"),
                ("GET", "/phone-pairing"),
                ("GET", f"/phone-pairing/{key}"),
                ("DELETE", f"/phone-pairing/{key}"),
            ):
                found = await c.request(method, path, {"access": "read"}, token=token)
                assert found.status == 401, path
        foreign = await c.request(
            "POST",
            "/phone-pairing",
            {"access": "read"},
            token=MUTATE,
            headers={"origin": "https://evil.example"},
        )
        assert foreign.status == 403

    run(tmp_path, scenario)


@pytest.mark.parametrize(
    "raw", [b"", b"{}", b'{"access":"admin"}', b'{"access":"read","x":1}', b" " * 100_000]
)
def test_odd_requests_make_no_code(tmp_path: Path, raw: bytes) -> None:
    async def scenario(c: AsgiClient) -> None:
        refused(await c.request("POST", "/phone-pairing", raw=raw, token=MUTATE))

    run(tmp_path, scenario)


def test_no_secret_reaches_a_log(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    secrets: list[str] = []

    async def scenario(c: AsgiClient) -> None:
        key = await begin(c, MUTATE)
        page = await claim(c, key)
        refused(await redeem(c, key, "w" * 43))
        assert (await approve(c, key, page["number"])).status == 200
        token = (await redeem(c, key, page["secret"])).data["token"]
        secrets.extend([MUTATE, key, page["secret"], page["number"], token])

    caplog.set_level(logging.DEBUG)
    run(tmp_path, scenario)
    assert len(secrets) == 5
    assert not [s for s in secrets if s in caplog.text]
