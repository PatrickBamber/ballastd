"""The built-in web GUI: static delivery, security headers and unchanged API gates."""

from __future__ import annotations

import re
from collections.abc import Iterator
from contextlib import contextmanager
from html.parser import HTMLParser
from importlib.resources import files
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from ballastd import __version__
from ballastd.api.auth import AuthConfig
from ballastd.api.runtime import ServerSettings
from ballastd.api.server import create_app
from ballastd.api.webui import CONTENT_SECURITY_POLICY, UI_PATHS
from tests.test_api import MUTATE, READ, make_config

ASSETS = {
    "app.js": "text/javascript",
    "style.css": "text/css",
    "icon.svg": "image/svg+xml",
}
PAGES = ("/ui", *(f"/ui/assets/{name}" for name in ASSETS))
TOKENS = AuthConfig.from_tokens(read=[READ], mutate=[MUTATE])


@contextmanager
def daemon(tmp_path: Path, auth: AuthConfig | None = None) -> Iterator[TestClient]:
    settings = ServerSettings(
        config=make_config(tmp_path), driver="fake", auth=auth or AuthConfig()
    )
    with TestClient(create_app(settings), base_url="http://127.0.0.1") as client:
        yield client


def bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def web_text(name: str) -> str:
    return files("ballastd").joinpath("web", name).read_text("utf-8")


class PageScan(HTMLParser):
    """Collect what a strict CSP would block or a browser would fetch."""

    def __init__(self) -> None:
        super().__init__()
        self.references: list[str] = []
        self.inline: list[str] = []
        self._open: str | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self._open = tag
        for name, value in attrs:
            if name in {"src", "href", "action"}:
                self.references.append(value or "")
            if name == "style" or name.startswith("on"):
                self.inline.append(f"{tag}[{name}]")

    def handle_endtag(self, tag: str) -> None:
        self._open = None

    def handle_data(self, data: str) -> None:
        if self._open in {"script", "style"} and data.strip():
            self.inline.append(f"<{self._open}>")


@pytest.mark.parametrize("auth", [None, TOKENS], ids=["open", "tokens"])
@pytest.mark.parametrize("path", PAGES)
def test_gui_files_load_without_a_token_under_strict_headers(
    tmp_path: Path, path: str, auth: AuthConfig | None
) -> None:
    with daemon(tmp_path, auth) as client:
        reply = client.get(path)
    assert reply.status_code == 200
    assert reply.headers["content-type"].partition(";")[0] == ASSETS.get(
        path.rpartition("/")[2], "text/html"
    )
    policy = reply.headers["content-security-policy"]
    assert policy == CONTENT_SECURITY_POLICY
    assert {
        "default-src 'self'",
        "script-src 'self'",
        "style-src 'self'",
        "object-src 'none'",
        "frame-ancestors 'none'",
    } <= set(policy.split("; "))
    assert "unsafe" not in policy
    assert reply.headers["x-content-type-options"] == "nosniff"
    assert reply.headers["referrer-policy"] == "no-referrer"
    assert "set-cookie" not in reply.headers


def test_page_is_self_contained_and_has_nothing_the_policy_blocks(tmp_path: Path) -> None:
    with daemon(tmp_path) as client:
        page = client.get("/ui")
        scan = PageScan()
        scan.feed(page.text)
        assert scan.inline == []
        targets = {str(page.url.join(reference).path) for reference in scan.references}
        assert targets == {f"/ui/assets/{name}" for name in ASSETS}
        assert all("//" not in reference for reference in scan.references)
        assert all(client.get(target).status_code == 200 for target in targets)
    for name in ("app.js", "style.css"):
        assert re.search(r"https?://|@import|url\(", web_text(name)) is None


def test_script_keeps_the_token_in_session_storage_and_never_builds_markup() -> None:
    script = web_text("app.js")
    assert "sessionStorage" in script
    for forbidden in (
        "localStorage",
        "document.cookie",
        "indexedDB",
        "innerHTML",
        "outerHTML",
        "insertAdjacentHTML",
        "document.write",
        "eval(",
        "new Function",
        "console.",
    ):
        assert forbidden not in script
    assert 'id="clear-token"' in web_text("index.html")


def test_gui_files_are_the_same_for_every_caller_and_carry_no_token(tmp_path: Path) -> None:
    with daemon(tmp_path / "a") as client:
        expected = {path: client.get(path).content for path in PAGES}
    with daemon(tmp_path / "b", TOKENS) as client:
        for path in PAGES:
            for headers in ({}, bearer(READ), bearer(MUTATE), bearer("x" * 24)):
                reply = client.get(path, params={"token": MUTATE}, headers=headers)
                assert reply.content == expected[path]
                exposed = reply.text + str(reply.headers)
                assert READ not in exposed
                assert MUTATE not in exposed


@pytest.mark.parametrize(
    "path",
    [
        "/ui/assets/index.html",
        "/ui/assets/missing.js",
        "/ui/assets/..%2f..%2fcli.py",
        "/ui/assets/%2e%2e/api/auth.py",
        "/ui/assets/",
        "/ui/other",
    ],
)
def test_only_listed_files_are_served(tmp_path: Path, path: str) -> None:
    with daemon(tmp_path / "a") as client:
        reply = client.get(path)
        assert reply.status_code == 404
        assert reply.json()["error"]["code"] == "not_found"
    with daemon(tmp_path / "b", TOKENS) as client:
        assert client.get(path).status_code == 401


def test_trailing_slash_redirects_to_the_page(tmp_path: Path) -> None:
    with daemon(tmp_path, TOKENS) as client:
        reply = client.get("/ui/")
        assert reply.url.path == "/ui"
        assert reply.status_code == 200


def test_gui_routes_are_read_only(tmp_path: Path) -> None:
    with daemon(tmp_path) as client:
        for path in PAGES:
            assert client.post(path).status_code == 405
            assert client.delete(path).status_code == 405
        assert client.post("/ui", headers={"Origin": "https://evil.example"}).status_code == 403


def test_api_still_needs_a_token(tmp_path: Path) -> None:
    with daemon(tmp_path, TOKENS) as client:
        assert client.get("/health").json() == {"status": "ok", "version": __version__}
        for path in ("/ready", "/status", "/doctor", "/leases", "/workloads", "/profiles"):
            reply = client.get(path)
            assert reply.status_code == 401, path
            assert reply.headers["www-authenticate"].startswith("Bearer")
        assert client.get("/reservations", headers=bearer("x" * 24)).status_code == 401
        assert client.post("/drain").status_code == 401
        assert client.post("/mcp", json={}).status_code == 401
        assert client.get("/openapi.json").status_code == 401
        assert client.get("/uix").status_code == 401
    assert "/status" not in UI_PATHS


def test_read_token_sees_every_view_but_cannot_change_anything(tmp_path: Path) -> None:
    with daemon(tmp_path, TOKENS) as client:
        for path in ("/status", "/profiles", "/ready"):
            assert client.get(path, headers=bearer(READ)).status_code == 200, path
        plan = client.post("/plan", json={"workload": "small"}, headers=bearer(READ))
        assert plan.status_code == 200
        for method, path, body in (
            ("POST", "/leases", {"workload": "small", "owner": "web-ui"}),
            ("POST", "/leases/lease-x/renew", {"owner": "web-ui"}),
            ("DELETE", "/leases/lease-x", {"owner": "web-ui"}),
            ("POST", "/workloads/w/stop", {"wait": True}),
            ("POST", "/reservations", {"bytes": 1, "owner": "web-ui"}),
            ("DELETE", "/reservations/rsv-x", {"owner": "web-ui"}),
            ("POST", "/drain", {"close": False}),
        ):
            reply = client.request(method, path, json=body, headers=bearer(READ))
            assert reply.status_code == 403, path
            assert "scope" in reply.json()["error"]["message"]


def test_requests_the_gui_sends_are_accepted(tmp_path: Path) -> None:
    headers = {**bearer(MUTATE), "Origin": "http://127.0.0.1"}
    with daemon(tmp_path, TOKENS) as client:
        started = client.post(
            "/leases", json={"workload": "small", "owner": "web-ui"}, headers=headers
        )
        assert started.status_code == 201
        lease = started.json()["lease"]["lease_id"]
        renewed = client.post(f"/leases/{lease}/renew", json={"owner": "web-ui"}, headers=headers)
        assert renewed.status_code == 200
        reserved = client.post(
            "/reservations",
            json={
                "pool": "unified",
                "bytes": 2**30,
                "ttl_s": 3600,
                "owner": "web-ui",
                "evict": False,
                "label": "render",
            },
            headers=headers,
        )
        assert reserved.status_code == 201
        status = client.get("/status", headers=headers).json()
        assert [w["lease_id"] for w in status["workloads"]] == [lease]
        assert status["pools"][0]["reservation_debt_bytes"] == 2**30
        assert re.fullmatch(r"\S.* \S+ \(\S+\)", status["host_os"])
        drained = client.post("/drain", json={"close": False}, headers=headers).json()
        assert drained["ok"]
        assert len(drained["released_reservations"]) == 1
        assert len(drained["stopped_workloads"]) == 1


def test_gui_routes_stay_out_of_the_api_schema(tmp_path: Path) -> None:
    spec = create_app(ServerSettings(config=make_config(tmp_path), driver="fake")).openapi()
    assert not [path for path in spec["paths"] if path.startswith("/ui")]
