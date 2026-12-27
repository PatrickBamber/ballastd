"""``/links``: linking machines from the dashboards of two real apps over loopback TLS."""

from __future__ import annotations

import asyncio
import base64
import json
import socket
from collections.abc import AsyncIterator, Awaitable, Callable
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
from fastapi import FastAPI

from ballastd.api.auth import AuthConfig
from ballastd.api.runtime import ServerSettings
from ballastd.api.server import create_app
from ballastd.link_scope import operation
from ballastd.link_store import Grant, LinkError, Store
from tests.asgi import AsgiClient, Resp, running
from tests.test_api import MUTATE, READ, make_config

TOKENS = AuthConfig.from_tokens(read=[READ], mutate=[MUTATE])


def app(base: Path, name: str, auth: AuthConfig = TOKENS, **api: Any) -> FastAPI:
    base.mkdir(parents=True, exist_ok=True)
    config = make_config(base, display_name=name)
    config = config.model_copy(update={"api": config.api.model_copy(update=api)})
    return create_app(
        ServerSettings(
            config=config,
            driver="fake",
            auth=auth,
            links_dir=base / "links" if config.api.links else None,
        )
    )


def address() -> dict[str, Any]:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return {"host": "127.0.0.1", "port": int(sock.getsockname()[1])}


@dataclass
class Machines:
    here: AsgiClient
    there: AsgiClient

    async def call(
        self, client: AsgiClient, method: str, path: str, body: object = None, *, status: int
    ) -> Any:
        found = await client.request(method, path, body, token=MUTATE)
        assert found.status == status, (method, path, found.data)
        return found.data

    async def invitation(self, at: dict[str, Any]) -> dict[str, Any]:
        return dict(await self.call(self.there, "POST", "/links/invitation", at, status=201))

    async def connect(self, invitation: str, *, status: int = 201, **more: object) -> Any:
        body = {"invitation": invitation, "name": "Two", **more}
        return await self.call(self.here, "POST", "/links/targets", body, status=status)

    async def pair(self, at: dict[str, Any], access: str = "read") -> tuple[str, str]:
        invited = await self.invitation(at)
        connected = await self.connect(invited["invitation"])
        target, dashboard = connected["fingerprint"], connected["dashboard_fingerprint"]
        path = f"/links/dashboards/{dashboard}/approve"
        await self.call(self.there, "POST", path, {"access": access}, status=200)
        return target, dashboard

    async def see(self, target: str) -> Resp:
        return await self.here.request("GET", f"/environments/{target}/status", token=READ)

    async def reason(self, target: str) -> str:
        found = await self.see(target)
        assert found.status == 503, found.data
        return str(found.data["error"]["details"][0]["reason"])


@asynccontextmanager
async def machines(base: Path) -> AsyncIterator[Machines]:
    async with (
        running(app(base / "one", "One")) as here,
        running(app(base / "two", "Two")) as there,
    ):
        yield Machines(here, there)


def test_an_invitation_pasted_into_a_dashboard_links_two_machines(tmp_path: Path) -> None:
    async def scenario() -> None:
        async with machines(tmp_path) as m:
            before = await m.call(m.there, "GET", "/links", status=200)
            assert before["enabled"] is True
            assert before["listener"] is None
            assert not (tmp_path / "two" / "links").exists()
            at = address()
            invited = await m.invitation(at)
            assert invited["expires_in_s"] == 300
            open_ = await m.call(m.there, "GET", "/links", status=200)
            assert open_["listener"] == {
                **at,
                "fingerprint": invited["fingerprint"],
                "open": True,
                "state": "open",
                "reason": None,
                "errno": None,
                "errno_name": None,
                "tries": 0,
            }
            assert open_["inviting_s"] > 0
            pasted = f"  {invited['invitation'][:30]}\n{invited['invitation'][30:]}  "
            connected = await m.connect(pasted)
            target, dashboard = connected["fingerprint"], connected["dashboard_fingerprint"]
            assert target == invited["fingerprint"]
            pending = await m.call(m.there, "GET", "/links", status=200)
            (asking,) = pending["dashboards"]
            assert (asking["fingerprint"], asking["name"], asking["access"]) == (
                dashboard,
                "One",
                None,
            )
            assert 0 < asking["expires_in_s"] <= 300
            assert await m.reason(target) == "waiting"
            approve = f"/links/dashboards/{dashboard}/approve"
            await m.call(m.there, "POST", approve, {"access": "read"}, status=200)
            seen = await m.see(target)
            assert seen.status == 200, seen.data
            assert "pools" in seen.data
            known = await m.call(m.here, "GET", "/links", status=200)
            (link,) = known["targets"]
            assert (link["name"], link["access"], link["known"], link["trouble"]) == (
                "Two",
                "read",
                True,
                None,
            )
            (asking,) = (await m.call(m.there, "GET", "/links", status=200))["dashboards"]
            assert asking["seen_s"] >= 0
            await m.call(m.there, "DELETE", f"/links/dashboards/{dashboard}", status=200)
            assert await m.reason(target) == "refused"
            await m.call(m.here, "DELETE", f"/links/targets/{target}", status=200)
            assert (await m.call(m.here, "GET", "/links", status=200))["targets"] == []
            assert not list((tmp_path / "one" / "links").glob("*.pem"))

    asyncio.run(scenario())


def test_pairing_again_replaces_the_key_only_when_asked(tmp_path: Path) -> None:
    async def scenario() -> None:
        async with machines(tmp_path) as m:
            at = address()
            target, first = await m.pair(at)
            invited = await m.invitation(at)
            refusal = await m.connect(invited["invitation"], status=409)
            assert refusal["error"]["code"] == "link_refused"
            connected = await m.connect(invited["invitation"], replace=True)
            second = connected["dashboard_fingerprint"]
            assert second != first
            keys = [p.stem for p in (tmp_path / "one" / "links").glob("*.pem")]
            assert keys == [second]
            assert await m.reason(target) == "waiting"

    asyncio.run(scenario())


def test_an_invitation_can_be_withdrawn(tmp_path: Path) -> None:
    async def scenario() -> None:
        async with machines(tmp_path) as m:
            invited = await m.invitation(address())
            await m.call(m.there, "DELETE", "/links/invitation", status=200)
            assert (await m.call(m.there, "GET", "/links", status=200))["inviting_s"] is None
            refusal = await m.connect(invited["invitation"], status=409)
            assert "invitation" in refusal["error"]["message"]
            assert not list((tmp_path / "one" / "links").glob("*.pem"))

    asyncio.run(scenario())


def test_why_a_machine_cannot_be_seen_is_told_apart(tmp_path: Path) -> None:
    async def scenario() -> None:
        at = address()
        async with running(app(tmp_path / "one", "One")) as here:
            async with running(app(tmp_path / "two", "Two")) as there:
                m = Machines(here, there)
                target, _ = await m.pair(at)
                assert (await m.see(target)).status == 200
            assert await m.reason(target) == "not_running"
            async with running(app(tmp_path / "three", "Three")) as other:
                await Machines(here, other).invitation(at)
                assert await m.reason(target) == "changed"

    asyncio.run(scenario())


def test_an_address_that_cannot_be_used_is_said_to_be(tmp_path: Path) -> None:
    async def scenario() -> None:
        async with machines(tmp_path) as m:
            with socket.socket() as taken:
                taken.bind(("127.0.0.1", 0))
                taken.listen()
                at = {"host": "127.0.0.1", "port": taken.getsockname()[1]}
                found = await m.call(m.there, "POST", "/links/invitation", at, status=409)
                assert "port free" in found["error"]["message"]
                shown = await m.call(m.there, "GET", "/links", status=200)
                assert shown["listener"] is None
                assert not list((tmp_path / "two" / "links").glob("*.pem"))
            await m.invitation(address())

    asyncio.run(scenario())


def test_an_address_that_cannot_be_used_leaves_the_listener_as_it_was(tmp_path: Path) -> None:
    async def scenario() -> None:
        first = address()
        async with running(app(tmp_path, "Two")) as there:
            found = await there.request("POST", "/links/invitation", first, token=MUTATE)
            assert found.status == 201, found.data
        with socket.socket() as old, socket.socket() as other:
            old.bind(("127.0.0.1", first["port"]))
            old.listen()
            other.bind(("127.0.0.1", 0))
            other.listen()
            async with running(app(tmp_path, "Two")) as there:
                taken = {"host": "127.0.0.1", "port": other.getsockname()[1]}
                found = await there.request("POST", "/links/invitation", taken, token=MUTATE)
                assert found.status == 409, found.data
                shown = await there.request("GET", "/links", token=MUTATE)
                listener = shown.data["listener"]
                assert (listener["port"], listener["open"]) == (first["port"], False)
                assert (listener["state"], listener["reason"], listener["errno_name"]) == (
                    "retrying",
                    "port_in_use",
                    "EADDRINUSE",
                )
                assert listener["errno"]
                assert listener["tries"] >= 1

    asyncio.run(scenario())


def test_only_a_request_can_be_refused(tmp_path: Path) -> None:
    async def scenario() -> None:
        async with machines(tmp_path) as m:
            at = address()
            target, dashboard = await m.pair(at)
            refuse = f"/links/dashboards/{dashboard}/refuse"
            kept = await m.call(m.there, "POST", refuse, status=409)
            assert "not waiting" in kept["error"]["message"]
            assert (await m.see(target)).status == 200
            invited = await m.invitation(at)
            asked = await m.connect(invited["invitation"], replace=True)
            refuse = f"/links/dashboards/{asked['dashboard_fingerprint']}/refuse"
            await m.call(m.there, "POST", refuse, status=200)
            assert (await m.see(target)).status != 200
            shown = await m.call(m.there, "GET", "/links", status=200)
            assert [d["fingerprint"] for d in shown["dashboards"]] == [dashboard]

    asyncio.run(scenario())


def test_without_a_token_nobody_is_let_in_but_everything_can_be_taken_back(tmp_path: Path) -> None:
    async def scenario() -> None:
        at = address()
        async with machines(tmp_path) as m:
            _, dashboard = await m.pair(at)
        async with running(app(tmp_path / "two", "Two", AuthConfig())) as there:
            shown = await there.request("GET", "/links")
            assert shown.data["may_share"] is False
            for path, body in (
                ("/links/invitation", at),
                (f"/links/dashboards/{dashboard}/approve", {"access": "control"}),
            ):
                found = await there.request("POST", path, body)
                assert found.status == 409
                assert "--create-tokens" in found.data["error"]["message"]
            again = await there.request("GET", "/links")
            assert again.data["inviting_s"] is None
            assert again.data["dashboards"][0]["access"] == "read"
            gone = await there.request("DELETE", f"/links/dashboards/{dashboard}")
            assert gone.status == 200

    asyncio.run(scenario())


def test_changes_at_the_same_time_wait_for_each_other(tmp_path: Path) -> None:
    stores = [Store(tmp_path / "links"), Store(tmp_path / "links")]

    def add(number: int) -> None:
        with stores[number % 2].edit() as state:
            state.grants[f"{number:064x}"] = Grant(certificate="", expires=0)

    with ThreadPoolExecutor(8) as pool:
        list(pool.map(add, range(16)))
    assert len(stores[0].read().grants) == 16


def test_a_change_that_would_wait_too_long_says_so(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("ballastd.link_store._PATIENCE_S", 0.05)
    one, other = Store(tmp_path / "links"), Store(tmp_path / "links")
    with one.edit():
        for store in (one, other):
            with pytest.raises(LinkError, match="try again"), store.edit():
                pass


def _invitation_with(**fields: object) -> str:
    data = base64.urlsafe_b64encode(json.dumps(fields).encode()).decode().rstrip("=")
    return f"ballast-link-{data}"


@pytest.mark.parametrize(
    "invitation",
    [
        "nonsense",
        "ballast-link-",
        "ballast-link-!!!!",
        "ballast-link-aGVsbG8",
        "ballast-link-" + "A" * 1500,
        _invitation_with(host="127.0.0.1", port=1),
        _invitation_with(host="127.0.0.1", port=0, fingerprint="a" * 64, code="c"),
        _invitation_with(host="127.0.0.1", port=1, fingerprint="a" * 64, code="c", more=1),
    ],
)
def test_what_is_no_invitation_is_refused(tmp_path: Path, invitation: str) -> None:
    async def scenario() -> None:
        async with running(app(tmp_path, "One")) as here:
            found = await here.request(
                "POST", "/links/targets", {"invitation": invitation, "name": "Two"}, token=MUTATE
            )
            assert found.status == 409, found.data
            assert "not an invitation" in found.data["error"]["message"]

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "body",
    [
        {"invitation": "x" * 3000, "name": "Two"},
        {"invitation": "x", "name": "  "},
        {"invitation": "x", "name": "a\nb"},
        {"invitation": "x", "name": "Two", "extra": 1},
    ],
)
def test_malformed_requests_are_rejected(tmp_path: Path, body: dict[str, Any]) -> None:
    async def scenario() -> None:
        async with running(app(tmp_path, "One")) as here:
            found = await here.request("POST", "/links/targets", body, token=MUTATE)
            assert found.status == 422, found.data

    asyncio.run(scenario())


def test_unknown_machines_are_refused(tmp_path: Path) -> None:
    async def scenario() -> None:
        async with running(app(tmp_path, "One")) as here:
            unknown = "a" * 64
            for method, path, body in (
                ("DELETE", f"/links/targets/{unknown}", None),
                ("DELETE", f"/links/dashboards/{unknown}", None),
                ("POST", f"/links/dashboards/{unknown}/approve", {"access": "read"}),
                ("POST", f"/links/dashboards/{unknown}/refuse", None),
            ):
                found = await here.request(method, path, body, token=MUTATE)
                assert found.data["error"]["code"] == "link_refused", (path, found.data)
            odd = await here.request("DELETE", "/links/targets/xyz", token=MUTATE)
            assert odd.status == 422

    asyncio.run(scenario())


def _link_routes(application: FastAPI) -> list[tuple[str, str]]:
    return [
        (
            method.upper(),
            path.replace("{fingerprint}", "a" * 64).replace("{proposal}", "p-" + "a" * 16),
        )
        for path, methods in application.openapi()["paths"].items()
        if path.startswith("/links")
        for method in methods
    ]


def test_every_route_needs_control_and_none_crosses_a_link(tmp_path: Path) -> None:
    application = app(tmp_path / "solo", "One")
    routes = _link_routes(application)
    assert len(routes) == 14
    assert [operation(method, path) for method, path in routes] == [None] * len(routes)

    async def scenario() -> None:
        async with machines(tmp_path) as m:
            target, _ = await m.pair(address(), "control")
            for method, path in routes:
                for client in (m.here, m.there):
                    denied = await client.request(method, path, {}, token=READ)
                    assert denied.status == 403, (method, path)
                    assert (await client.request(method, path, {})).status == 401
                if method in {"GET", "POST", "DELETE"}:
                    across = await m.here.request(
                        method, f"/environments/{target}{path}", {}, token=MUTATE
                    )
                    assert across.status == 404, (method, path, across.data)

    asyncio.run(scenario())


async def until(check: Callable[[], Awaitable[bool]]) -> None:
    async with asyncio.timeout(5):
        while not await check():
            await asyncio.sleep(0.02)


async def overview(client: AsgiClient, token: str = MUTATE) -> dict[str, Any]:
    found = await client.request("GET", "/environments", token=token)
    assert found.status == 200, found.data
    return dict(found.data)


def test_the_dashboard_shares_back_and_shows_how_each_machine_is_doing(tmp_path: Path) -> None:
    async def scenario() -> None:
        async with machines(tmp_path) as m:
            target, _ = await m.pair(address(), "control")
            first = await overview(m.there)
            (dashboard,) = first["inbound"]
            assert (dashboard["name"], dashboard["access"]) == ("One", "control")
            body = {"access": "control", "address": address()}
            path = f"/links/targets/{target}/share-back"
            assert await m.call(m.here, "POST", path, body, status=200) == {"state": "done"}
            (link,) = (await m.call(m.here, "GET", "/links", status=200))["targets"]
            assert (link["two_way"], link["offer"]) == (True, "done")
            assert link["routes"][0]["kind"] == "loopback"
            assert link["routes"][0]["address"].startswith("127.0.0.1:")
            shown = await m.call(m.there, "GET", "/links", status=200)
            (seen_by,) = shown["dashboards"]
            (sees,) = shown["targets"]
            assert seen_by["machine"] == sees["fingerprint"]
            assert sees["dashboard"] == seen_by["fingerprint"]
            assert seen_by["introduced_by"] is None
            assert (shown["proposals"], shown["introducible"]) == ([], [])
            here = await overview(m.here)
            local, peer = here["environments"]
            assert (local["id"], local["direction"], local["state"]) == ("local", "self", "online")
            assert (local["routes"], local["preference"]) == ([], "normal")
            assert (peer["direction"], peer["state"], peer["reason"]) == ("both", "online", None)
            assert peer["last_ok_s"] >= 0
            assert peer["routes"][0]["state"] == "in_use"
            assert "address" in peer["routes"][0]
            assert here["inbound"] == []
            reader = await overview(m.here, READ)
            assert {found["access"] for found in reader["environments"]} == {"read"}
            assert set(reader["environments"][1]["routes"][0]) == {"kind", "state", "latency_ms"}
            there = await overview(m.there)
            assert [found["direction"] for found in there["environments"]] == ["self", "both"]

    asyncio.run(scenario())


def test_preferences_stay_here_and_rank_the_placement(tmp_path: Path) -> None:
    async def scenario() -> None:
        async with machines(tmp_path) as m:
            target, _ = await m.pair(address(), "control")
            for machine, preference in (("local", "less"), (target, "manual")):
                body = {"machine": machine, "preference": preference}
                await m.call(m.here, "POST", "/links/preferences", body, status=200)
            here = await overview(m.here)
            assert [found["preference"] for found in here["environments"]] == ["less", "manual"]
            (dashboard,) = (await overview(m.there))["inbound"]
            assert "preference" not in dashboard
            refused = await m.call(
                m.here,
                "POST",
                "/links/preferences",
                {"machine": "b" * 64, "preference": "prefer"},
                status=409,
            )
            assert "unknown machine" in refused["error"]["message"]
            bad = {"machine": "local", "preference": "never"}
            await m.call(m.here, "POST", "/links/preferences", bad, status=422)
            await m.call(m.here, "DELETE", f"/links/machines/{target}", status=200)
            state = Store(tmp_path / "one" / "links").read()
            assert state.preferences == {"local": "less"}

    asyncio.run(scenario())


def test_a_suggestion_is_approved_and_unlinking_tells_the_other(tmp_path: Path) -> None:
    async def scenario() -> None:
        async with machines(tmp_path) as m:
            at = address()
            target, _ = await m.pair(at, "read")
            invited = await m.invitation(at)
            listen = address()
            connected = await m.connect(
                invited["invitation"], replace=True, share_back="read", address=listen
            )
            path = f"/links/dashboards/{connected['dashboard_fingerprint']}/approve"
            await m.call(m.there, "POST", path, {"access": "read"}, status=200)

            async def proposed() -> bool:
                await m.see(target)
                return bool((await m.call(m.there, "GET", "/links", status=200))["proposals"])

            await until(proposed)
            (found,) = (await m.call(m.there, "GET", "/links", status=200))["proposals"]
            assert (found["kind"], found["name"], found["access"], found["state"]) == (
                "offer",
                "One",
                "read",
                "waiting",
            )
            assert 0 < found["expires_in_s"] <= 24 * 3600
            path = f"/links/proposals/{found['id']}"
            await m.call(m.there, "POST", f"{path}/approve", {}, status=200)
            back = f"/links/targets/{target}/share-back"
            done = await m.call(m.here, "POST", back, {"access": "read"}, status=200)
            assert done == {"state": "done"}
            await m.call(m.there, "POST", f"{path}/refuse", status=409)
            (link,) = (await m.call(m.here, "GET", "/links", status=200))["targets"]
            gone = await m.call(m.here, "DELETE", f"/links/machines/{target}", status=200)
            assert gone == {"state": "unlinked", "told": True, "untied": 0}
            shown = await m.call(m.here, "GET", "/links", status=200)
            assert (shown["targets"], shown["dashboards"]) == ([], [])
            shown = await m.call(m.there, "GET", "/links", status=200)
            assert shown["targets"] == []
            assert [d["machine"] for d in shown["dashboards"]] == [None]
            assert link["two_way"] is True

    asyncio.run(scenario())


def test_without_a_token_the_way_back_cannot_be_opened(tmp_path: Path) -> None:
    async def scenario() -> None:
        async with running(app(tmp_path, "One", AuthConfig())) as here:
            unknown = "a" * 64
            for path, body in (
                (f"/links/targets/{unknown}/share-back", {"access": "control"}),
                (
                    "/links/targets",
                    {
                        "invitation": _invitation_with(
                            host="127.0.0.1", port=1, fingerprint=unknown, code="c"
                        ),
                        "name": "Two",
                        "share_back": "read",
                        "address": address(),
                    },
                ),
                (f"/links/proposals/p-{'a' * 16}/approve", {"access": "control"}),
                ("/links/introductions", {"a": unknown, "b": "b" * 64}),
            ):
                found = await here.request("POST", path, body)
                assert found.status == 409, (path, found.data)
                assert "--create-tokens" in found.data["error"]["message"], path
            assert not (tmp_path / "links").exists()

    asyncio.run(scenario())


def test_the_dashboard_introduces_two_machines(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("ballastd.links._TICK_S", 0.02)
    monkeypatch.setattr("ballastd.links._BACKOFF_S", 0.02)
    monkeypatch.setattr("ballastd.links._LONGEST_BACKOFF_S", 0.05)

    async def scenario() -> None:
        async with (
            running(app(tmp_path / "one", "One")) as one,
            running(app(tmp_path / "two", "Two")) as two,
            running(app(tmp_path / "three", "Three")) as three,
        ):
            targets = []
            for other in (two, three):
                m = Machines(one, other)
                target, _ = await m.pair(address(), "control")
                body = {"access": "control", "address": address()}
                path = f"/links/targets/{target}/share-back"
                done = await m.call(one, "POST", path, body, status=200)
                assert done == {"state": "done"}
                targets.append(target)
            m = Machines(one, two)
            shown = await m.call(one, "GET", "/links", status=200)
            (pair,) = shown["introducible"]
            assert {pair["a_name"], pair["b_name"]} == {"Two"}
            sent = await m.call(
                one, "POST", "/links/introductions", {"a": pair["a"], "b": pair["b"]}, status=200
            )
            assert (sorted(sent["sent"]), sent["failed"]) == (sorted(targets), [])
            for other, wanted in ((two, targets[1]), (three, targets[0])):
                (found,) = (await m.call(other, "GET", "/links", status=200))["proposals"]
                assert (found["kind"], found["from_name"], found["fingerprint"]) == (
                    "introduction",
                    "One",
                    wanted,
                )
                assert found["access"] is None
                assert "code" not in found
                path = f"/links/proposals/{found['id']}/approve"
                refused = await m.call(other, "POST", path, {}, status=409)
                assert "choose" in refused["error"]["message"]
                await m.call(other, "POST", path, {"access": "read"}, status=200)

            async def linked() -> bool:
                views = [await m.call(o, "GET", "/links", status=200) for o in (two, three)]
                return all(
                    len(view["targets"]) == 2 and all(t["two_way"] for t in view["targets"])
                    for view in views
                )

            await until(linked)
            view = await m.call(two, "GET", "/links", status=200)
            assert sorted(d["introduced_by"] or "" for d in view["dashboards"]) == ["", "One"]

    asyncio.run(scenario())


def test_links_false_turns_them_off(tmp_path: Path) -> None:
    async def scenario() -> None:
        async with running(app(tmp_path, "One", links=False)) as here:
            found = await here.request("GET", "/links", token=MUTATE)
            assert found.data == {"enabled": False, "reason": "off"}
            refused = await here.request("POST", "/links/invitation", address(), token=MUTATE)
            assert refused.status == 404
            assert not (tmp_path / "links").exists()

    asyncio.run(scenario())
