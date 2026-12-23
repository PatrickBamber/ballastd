"""Which web pages may change something, and what ``GET /about`` tells them."""

from __future__ import annotations

import json
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi.testclient import TestClient

from ballastd import __version__, buildinfo
from ballastd.api import service
from ballastd.api.auth import (
    AuthConfig,
    Origin,
    browser_refusal,
    ensure_origins_allowed,
)
from ballastd.api.runtime import ServerSettings
from ballastd.api.server import create_app
from ballastd.config import ApiConfig
from ballastd.errors import ConfigError
from tests.test_api import MUTATE, READ, make_config

TOKENS = AuthConfig.from_tokens(read=[READ], mutate=[MUTATE])
USERINFO = "user" + ":" + "pw" + "@"
ALLOWED = "https://ballast.example"

SAME_ORIGIN = [
    ("http://ballast.example:7433", "ballast.example:7433"),
    ("http://192.0.2.10:7433", "192.0.2.10:7433"),
    ("http://ballast.example", "ballast.example"),
    ("http://ballast.example", "ballast.example:80"),
    ("http://ballast.example:80", "ballast.example"),
    ("https://ballast.example", "ballast.example"),
    ("https://ballast.example", "ballast.example:443"),
    ("http://[2001:db8::1]:7433", "[2001:db8::1]:7433"),
    ("https://[2001:db8::1]", "[2001:db8::1]"),
    ("http://Ballast.Example:7433", "ballast.example:7433"),
]

FOREIGN = [
    ("http://ballast.example:7434", "ballast.example:7433"),
    ("http://ballast.example", "ballast.example:7433"),
    ("http://ballast.example:7433", "ballast.example"),
    ("https://ballast.example", "ballast.example:80"),
    ("http://ballast.example", "ballast.example:443"),
    ("http://other.example:7433", "ballast.example:7433"),
    ("http://ballast.example.evil.example:7433", "ballast.example:7433"),
    ("http://evil-ballast.example:7433", "ballast.example:7433"),
    ("http://ballast.example.:7433", "ballast.example:7433"),
    ("http://127.0.0.1.evil.example", "ballast.example:7433"),
    ("http://localhost.evil.example", "ballast.example:7433"),
    ("http://[2001:db8::2]:7433", "[2001:db8::1]:7433"),
    ("null", "ballast.example:7433"),
    ("", "ballast.example:7433"),
    ("junk", "ballast.example:7433"),
    ("ballast.example:7433", "ballast.example:7433"),
    ("ftp://ballast.example", "ballast.example"),
    ("http://ballast.example:7433/", "ballast.example:7433"),
    ("http://ballast.example:99999", "ballast.example:99999"),
    ("http://[2001:db8::1", "[2001:db8::1"),
    (f"http://{USERINFO}ballast.example:7433", "ballast.example:7433"),
]


@contextmanager
def daemon(
    tmp_path: Path, auth: AuthConfig | None = None, allowed: tuple[str, ...] = ()
) -> Iterator[TestClient]:
    config = make_config(tmp_path)
    if allowed:
        config = config.model_copy(update={"api": ApiConfig(allowed_origins=allowed)})
    settings = ServerSettings(config=config, driver="fake", auth=auth or AuthConfig())
    with TestClient(create_app(settings), base_url="http://127.0.0.1") as client:
        yield client


def headers(token: str | None, origin: str | None, host: str) -> dict[str, str]:
    found = {"Host": host}
    if origin is not None:
        found["Origin"] = origin
    if token is not None:
        found["Authorization"] = f"Bearer {token}"
    return found


def change(client: TestClient, sent: dict[str, str]) -> list[Any]:
    return [
        client.post("/plan", json={"workload": "small"}, headers=sent),
        client.post("/drain", json={"close": False}, headers=sent),
    ]


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("http://ballast.example", Origin("http", "ballast.example", 80)),
        ("https://ballast.example", Origin("https", "ballast.example", 443)),
        ("HTTPS://Ballast.Example:8443", Origin("https", "ballast.example", 8443)),
        ("http://192.0.2.10:7433", Origin("http", "192.0.2.10", 7433)),
        ("http://[2001:db8::1]:7433", Origin("http", "2001:db8::1", 7433)),
    ],
)
def test_an_origin_is_scheme_host_and_port(text: str, expected: Origin) -> None:
    assert Origin.parse(text) == expected


@pytest.mark.parametrize(
    "text",
    [
        "null",
        "",
        "*",
        "junk",
        "ballast.example",
        "//ballast.example",
        "http://",
        "ftp://ballast.example",
        "file:///tmp/x",
        "ws://ballast.example",
        "http://ballast.example/",
        "http://ballast.example/ui",
        "http://ballast.example?q",
        "http://ballast.example?",
        "http://ballast.example#f",
        " http://ballast.example",
        "http://ballast.example:abc",
        "http://ballast.example:65536",
        "http://[2001:db8::1",
        "http://ex\N{LATIN SMALL LETTER A WITH ACUTE}mple.example",
        f"http://{USERINFO}ballast.example",
        "http://@ballast.example",
    ],
)
def test_anything_else_is_no_origin(text: str) -> None:
    assert Origin.parse(text) is None


@pytest.mark.parametrize(("origin", "host"), SAME_ORIGIN)
def test_the_daemons_own_page_is_served(origin: str, host: str) -> None:
    page = Origin.parse(origin)
    assert page is not None
    assert page.serves(host)
    assert browser_refusal(origin, host, auth_enabled=True, over_tcp=True) is None


@pytest.mark.parametrize(("origin", "host"), FOREIGN)
def test_another_page_is_refused(origin: str, host: str) -> None:
    page = Origin.parse(origin)
    assert page is None or not page.serves(host)
    why = browser_refusal(origin, host, auth_enabled=True, over_tcp=True)
    assert why is not None
    assert "allowed_origins" in why


@pytest.mark.parametrize("host", [None, "", f"{USERINFO}ballast.example", "ballast.example/x"])
def test_a_host_header_that_is_no_address_serves_nothing(host: str | None) -> None:
    assert not Origin("http", "ballast.example", 80).serves(host)


@pytest.mark.parametrize(
    "host", ["ballast.example:7433", "192.0.2.10:7433", "[2001:db8::1]:7433", "ballast.example"]
)
def test_without_tokens_equal_origin_and_host_prove_nothing(host: str) -> None:
    for over_tcp in (True, False):
        why = browser_refusal(f"http://{host}", host, auth_enabled=False, over_tcp=over_tcp)
        assert why is not None
        assert why.startswith("origin not allowed: without bearer tokens")


def test_allowed_origins_count_only_with_tokens() -> None:
    allowed = [Origin("https", "ballast.example", 443)]
    refused = browser_refusal(
        ALLOWED, "127.0.0.1", auth_enabled=False, over_tcp=True, allowed_origins=allowed
    )
    assert refused is not None
    accepted = browser_refusal(
        ALLOWED, "127.0.0.1", auth_enabled=True, over_tcp=True, allowed_origins=allowed
    )
    assert accepted is None


def test_allowed_origins_without_tokens_refuse_to_start(tmp_path: Path) -> None:
    origins = [Origin("https", "ballast.example", 443)]
    ensure_origins_allowed([], AuthConfig())
    ensure_origins_allowed(origins, AuthConfig.from_tokens(read=[READ]))
    with pytest.raises(ConfigError, match="allowed_origins needs bearer-token auth"):
        ensure_origins_allowed(origins, AuthConfig())
    config = make_config(tmp_path).model_copy(update={"api": ApiConfig(allowed_origins=(ALLOWED,))})
    with pytest.raises(ConfigError, match="allowed_origins needs bearer-token auth"):
        ServerSettings(config=config, driver="fake")
    with pytest.raises(ConfigError, match="allowed_origins needs bearer-token auth"):
        ServerSettings(config=config, driver="fake", tcp=False, uds=tmp_path / "s")


@pytest.mark.parametrize(
    "origin",
    [
        "https://ballast.example/",
        "https://ballast.example/ui",
        "*",
        "ballast.example",
        "ftp://ballast.example",
        "ws://ballast.example",
        "null",
        f"https://{USERINFO}ballast.example",
    ],
)
def test_the_configuration_takes_only_exact_origins(origin: str) -> None:
    with pytest.raises(ValueError, match=r"is not an origin|allowed_origins"):
        ApiConfig(allowed_origins=(origin,))


def test_the_configuration_normalises_accepted_origins() -> None:
    config = ApiConfig(allowed_origins=(ALLOWED, f"{ALLOWED}:443", "http://[2001:db8::1]:8080"))
    assert config.origins == {
        Origin("https", "ballast.example", 443),
        Origin("http", "2001:db8::1", 8080),
    }


@pytest.mark.parametrize(("origin", "host"), SAME_ORIGIN)
def test_the_daemons_own_page_may_change_things(tmp_path: Path, origin: str, host: str) -> None:
    with daemon(tmp_path, TOKENS) as client:
        assert [r.status_code for r in change(client, headers(MUTATE, origin, host))] == [200, 200]


@pytest.mark.parametrize(
    ("origin", "host"), [(o, h) for o, h in FOREIGN if o.isascii() and "[2001:db8::1" not in o]
)
def test_a_foreign_page_gets_403(tmp_path: Path, origin: str, host: str) -> None:
    with daemon(tmp_path, TOKENS) as client:
        for reply in change(client, headers(MUTATE, origin, host)):
            assert reply.status_code == 403
            assert reply.json()["error"]["code"] == "forbidden"
            assert "allowed_origins" in reply.json()["error"]["message"]


@pytest.mark.parametrize("token", [None, "x" * 24])
def test_the_own_page_still_needs_a_valid_token(tmp_path: Path, token: str | None) -> None:
    host = "ballast.example:7433"
    with daemon(tmp_path, TOKENS, (ALLOWED,)) as client:
        for origin in (f"http://{host}", ALLOWED, "https://evil.example"):
            for reply in change(client, headers(token, origin, host)):
                assert reply.status_code == 401


@pytest.mark.parametrize(
    "host", ["ballast.example:7433", "192.0.2.10:7433", "[2001:db8::1]:7433", "rebound.example"]
)
def test_dns_rebinding_stays_refused_without_tokens(tmp_path: Path, host: str) -> None:
    with daemon(tmp_path) as client:
        for reply in change(client, headers(None, f"http://{host}", host)):
            assert reply.status_code == 403
        status = client.get("/status").json()
        assert status["leases"] == []
        acquired = client.post(
            "/leases",
            json={"workload": "small", "owner": "page"},
            headers=headers(None, f"http://{host}", host),
        )
        assert acquired.status_code == 403
        assert client.get("/status").json()["workloads"] == []


def test_an_allowed_origin_is_accepted_only_exactly(tmp_path: Path) -> None:
    host = "127.0.0.1:7433"
    with daemon(tmp_path, TOKENS, (ALLOWED,)) as client:
        for origin in (ALLOWED, f"{ALLOWED}:443"):
            replies = change(client, headers(MUTATE, origin, host))
            assert [r.status_code for r in replies] == [200, 200], origin
        for origin in (
            "http://ballast.example",
            f"{ALLOWED}:8443",
            "https://sub.ballast.example",
            "https://ballast.example.evil.example",
            f"{ALLOWED}/",
            "null",
        ):
            replies = change(client, headers(MUTATE, origin, host))
            assert [r.status_code for r in replies] == [403, 403], origin


def test_a_read_token_is_told_to_use_a_control_token(tmp_path: Path) -> None:
    host = "ballast.example:7433"
    with daemon(tmp_path, TOKENS) as client:
        sent = headers(READ, f"http://{host}", host)
        planned, drained = change(client, sent)
        assert planned.status_code == 200
        assert drained.status_code == 403
        message = drained.json()["error"]["message"]
        assert "read-only" in message
        assert "control token" in message
        assert "mutate" in message


@pytest.mark.parametrize(
    ("auth", "token", "access"),
    [(None, None, "open"), (TOKENS, READ, "read"), (TOKENS, MUTATE, "control")],
)
def test_about_says_what_the_caller_may_do(
    tmp_path: Path, auth: AuthConfig | None, token: str | None, access: str
) -> None:
    sent = {} if token is None else {"Authorization": f"Bearer {token}"}
    with daemon(tmp_path, auth) as client:
        reply = client.get("/about", headers=sent)
    assert reply.status_code == 200
    body = reply.json()
    assert set(body) == {"version", "commit", "driver", "host_os", "access"}
    assert (body["version"], body["driver"], body["access"]) == (__version__, "fake", access)
    assert READ not in reply.text
    assert MUTATE not in reply.text
    assert "://" not in reply.text


@pytest.mark.parametrize("token", [None, "x" * 24])
def test_about_needs_a_token_when_tokens_are_set(tmp_path: Path, token: str | None) -> None:
    sent = {} if token is None else {"Authorization": f"Bearer {token}"}
    with daemon(tmp_path, TOKENS) as client:
        assert client.get("/about", headers=sent).status_code == 401
        assert client.get("/activity", headers=sent).status_code == 401


def direct_url(**fields: Any) -> str:
    return json.dumps({"url": f"https://{USERINFO}git.example/private/repo.git", **fields})


COMMIT = "0123456789abcdef0123456789abcdef01234567"


@pytest.mark.parametrize(
    ("text", "commit"),
    [
        (direct_url(vcs_info={"vcs": "git", "commit_id": COMMIT}), COMMIT[:12]),
        (
            direct_url(vcs_info={"vcs": "git", "requested_revision": "main", "commit_id": COMMIT}),
            COMMIT[:12],
        ),
        (direct_url(vcs_info={"vcs": "git", "commit_id": "f" * 64}), "f" * 12),
        (direct_url(archive_info={"hashes": {"sha256": "a" * 64}}), None),
        (direct_url(dir_info={"editable": True}), None),
        (direct_url(vcs_info={"vcs": "git"}), None),
        (direct_url(vcs_info=None), None),
        (direct_url(vcs_info=[COMMIT]), None),
        (direct_url(vcs_info={"commit_id": 12345}), None),
        (direct_url(vcs_info={"commit_id": "abc123"}), None),
        (direct_url(vcs_info={"commit_id": COMMIT.upper()}), None),
        (direct_url(vcs_info={"commit_id": COMMIT + "\n"}), None),
        (direct_url(vcs_info={"commit_id": "g" * 40}), None),
        (direct_url(vcs_info={"commit_id": f"https://{USERINFO}git.example"}), None),
        (None, None),
        ("", None),
        ("not json", None),
        ("[]", None),
        ("1", None),
        ('"text"', None),
        ("null", None),
    ],
)
def test_only_a_commit_is_read_from_direct_url(text: str | None, commit: str | None) -> None:
    assert buildinfo.commit_of(text) == commit


def test_the_build_commit_comes_from_the_installation(monkeypatch: pytest.MonkeyPatch) -> None:
    text = direct_url(vcs_info={"commit_id": COMMIT})
    installed = SimpleNamespace(read_text=lambda name: text if name == "direct_url.json" else None)
    monkeypatch.setattr(buildinfo, "distribution", lambda _: installed)
    assert buildinfo.build_commit() == COMMIT[:12]

    def unreadable(_: str) -> str:
        raise OSError("denied")

    monkeypatch.setattr(buildinfo, "distribution", lambda _: SimpleNamespace(read_text=unreadable))
    assert buildinfo.build_commit() is None


def test_about_shows_the_commit_but_no_url(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(service, "build_commit", lambda: COMMIT[:12])
    with daemon(tmp_path) as client:
        reply = client.get("/about")
    assert reply.json()["commit"] == COMMIT[:12]
    assert "git.example" not in reply.text
