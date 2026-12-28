"""The built-in web GUI: static delivery, security headers and unchanged API gates."""

from __future__ import annotations

import inspect
import io
import json
import re
import shutil
import subprocess
import tokenize
from collections.abc import Iterator
from contextlib import contextmanager
from functools import cache
from html.parser import HTMLParser
from importlib.resources import files
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from ballastd import __version__
from ballastd.api import webui
from ballastd.api.auth import AuthConfig
from ballastd.api.runtime import ServerSettings
from ballastd.api.server import create_app, install_gates
from ballastd.api.webui import CONTENT_SECURITY_POLICY, UI_PATHS
from tests.test_api import MUTATE, READ, make_config

ASSETS = {
    "app.js": "text/javascript",
    "environments.js": "text/javascript",
    "machines.js": "text/javascript",
    "pairing.js": "text/javascript",
    "signin.js": "text/javascript",
    "qr.js": "text/javascript",
    "phone.js": "text/javascript",
    "tour.js": "text/javascript",
    "map.js": "text/javascript",
    "suggestions.js": "text/javascript",
    "style.css": "text/css",
    "fleet.css": "text/css",
    "setup.css": "text/css",
    "start.js": "text/javascript",
    "advanced.js": "text/javascript",
    "dom.js": "text/javascript",
    "charts.js": "text/javascript",
    "detail.js": "text/javascript",
    "visual.js": "text/javascript",
    "memory.js": "text/javascript",
    "owners.js": "text/javascript",
    "starting.js": "text/javascript",
    "live.js": "text/javascript",
    "recorder.js": "text/javascript",
    "advise.js": "text/javascript",
    "tuning.js": "text/javascript",
    "ownership.js": "text/javascript",
    "memory.css": "text/css",
    "guard-panels.css": "text/css",
    "status-green.png": "image/png",
    "status-amber.png": "image/png",
    "status-red.png": "image/png",
}
PAGES = ("/ui", *(f"/ui/assets/{name}" for name in ASSETS))
SCRIPTS = (
    "dom.js",
    "charts.js",
    "owners.js",
    "starting.js",
    "memory.js",
    "advise.js",
    "tuning.js",
    "live.js",
    "recorder.js",
    "ownership.js",
    "visual.js",
    "detail.js",
    "machines.js",
    "pairing.js",
    "signin.js",
    "qr.js",
    "phone.js",
    "tour.js",
    "start.js",
    "advanced.js",
    "environments.js",
    "map.js",
    "suggestions.js",
    "app.js",
)
STYLES = ("style.css", "memory.css", "fleet.css", "setup.css", "guard-panels.css")
HARNESS = Path(__file__).with_name("webui_harness.mjs")
NODE = shutil.which("node")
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
        self.links: list[dict[str, str | None]] = []
        self._open: str | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self._open = tag
        if tag == "a":
            self.links.append(dict(attrs))
        for name, value in attrs:
            if tag == "a":
                continue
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
        targets = {
            str(page.url.join(reference).path)
            for reference in scan.references
            if reference[0] != "#"
        }
        by_script = {*SCRIPTS[:-1], "status-green.png", "status-red.png"}
        assert targets == {f"/ui/assets/{name}" for name in ASSETS.keys() - by_script}
        for link in scan.links:
            assert (link["href"] or "").startswith("https://github.com/PatrickBamber/ballastd")
            assert link["rel"] == "noopener noreferrer"
            assert not [name for name in link if name == "style" or name.startswith("on")]
        forms = {
            (link["href"] or "").partition("?template=")[2]
            for link in scan.links
            if "/issues/new" in (link["href"] or "")
        }
        assert forms == {"bug_report.yml", "feature_request.yml"}
        templates = Path(__file__).parents[1] / ".github" / "ISSUE_TEMPLATE"
        assert all((templates / form).is_file() for form in forms)
        assert all("//" not in reference for reference in scan.references)
        assert all(client.get(target).status_code == 200 for target in targets)
    for name in (*SCRIPTS, *STYLES):
        text = web_text(name).replace('"http://www.w3.org/2000/svg"', "")
        text = text.replace("`url(#arrow-${kind})`", "")
        assert re.search(r"https?://|@import|url\(", text) is None


def test_script_keeps_the_token_in_session_storage_and_never_builds_markup() -> None:
    tour = web_text("tour.js")
    assert re.findall(r"localStorage\.\w+\([^)]*\)", tour) == [
        "localStorage.getItem(SEEN_KEY)",
        'localStorage.setItem(SEEN_KEY, "1")',
    ]
    script = "".join(map(web_text, SCRIPTS)).replace(tour, tour.replace("localStorage", ""))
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


def test_start_never_evicts_what_was_not_approved(tmp_path: Path) -> None:
    with daemon(tmp_path) as client:
        plan = client.post("/plan", json={"workload": "big"}).json()
        assert plan["victims"] == []
        other = client.post("/leases", json={"workload": "small", "owner": "agent"}).json()
        body = {"workload": "big", "owner": "web-ui", "approved_victims": plan["victims"]}

        refused = client.post("/leases", json=body)
        assert refused.status_code == 409
        assert refused.json()["error"]["code"] == "eviction_not_approved"
        assert other["workload_id"] in refused.json()["error"]["message"]
        status = client.get("/status").json()
        assert [(w["workload_id"], w["state"]) for w in status["workloads"]] == [
            (other["workload_id"], "running")
        ]
        assert [lease["owner"] for lease in status["leases"]] == ["agent"]

        approved = client.post("/leases", json={**body, "approved_victims": [other["workload_id"]]})
        assert approved.status_code == 201
        assert approved.json()["evicted"] == [other["workload_id"]]


def test_mcp_acquire_honours_approved_victims(tmp_path: Path) -> None:
    def acquire(client: TestClient, workload: str, **extra: object) -> Any:
        arguments = {"workload": workload, "owner": "agent", **extra}
        call = {"name": "acquire_lease", "arguments": arguments}
        message = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": call}
        return client.post("/mcp", json=message).json()["result"]

    with daemon(tmp_path) as client:
        assert acquire(client, "small")["isError"] is False
        refused = acquire(client, "big", approved_victims=[])
        assert refused["isError"] is True
        assert refused["structuredContent"]["error"]["code"] == "eviction_not_approved"
        assert acquire(client, "big")["isError"] is False


def test_authentication_runs_before_the_browser_check(tmp_path: Path) -> None:
    foreign = {"Origin": "https://evil.example"}
    with daemon(tmp_path, TOKENS) as client:
        assert client.post("/drain", headers=foreign).status_code == 401
        assert client.post("/drain", headers={**foreign, **bearer(MUTATE)}).status_code == 403


def test_gui_sources_have_no_inline_comments() -> None:
    for source in (inspect.getsource(webui), inspect.getsource(install_gates)):
        tokens = tokenize.generate_tokens(io.StringIO(source).readline)
        assert [t.string for t in tokens if t.type == tokenize.COMMENT] == []
    assert "<!--" not in web_text("index.html")


@cache
def _scripts_in(session: Path) -> Path:
    directory = session / "webui-scripts"
    directory.mkdir()
    (directory / "package.json").write_text('{"type": "module"}', "utf-8")
    for name in SCRIPTS:
        (directory / name).write_text(web_text(name), "utf-8")
    return directory


def shared_scripts(tmp_path: Path) -> Path:
    """The shipped scripts, written once for all tests of this run, which only read them."""
    return _scripts_in(tmp_path.parent)


def run_script(tmp_path: Path, scenario: str, given: str = "{}") -> dict[str, Any]:
    """Run the shipped ``app.js`` in Node against a stub page and a scripted daemon. ``given``
    goes in as standard input: a command line of Windows ends at 32,767 characters."""
    assert NODE is not None
    script = shared_scripts(tmp_path) / "app.js"
    done = subprocess.run(
        [NODE, str(HARNESS), str(script), scenario],
        input=given,
        capture_output=True,
        encoding="utf-8",
        timeout=30,
        check=False,
    )
    assert done.returncode == 0, done.stderr
    result = json.loads(done.stdout)
    assert isinstance(result, dict)
    return result


def names(dialog: dict[str, Any]) -> list[str]:
    return [item[0] for group in dialog["groups"] for item in group["items"]]


@pytest.mark.skipif(NODE is None, reason="needs Node.js to run the GUI script")
class TestScript:
    @pytest.mark.parametrize(
        "scenario",
        [
            "token_switch_during_plan",
            "token_switch_during_plan_with_victims",
            "token_switch_during_dialog",
        ],
    )
    def test_pending_start_ends_with_its_session(self, tmp_path: Path, scenario: str) -> None:
        result = run_script(tmp_path, scenario)
        assert [(c["path"], c["token"]) for c in result["calls"]] == [
            ("plan", "Bearer " + "a" * 24)
        ]
        assert result["dialog"]["open"] is False

    def test_pending_actions_of_an_ended_session_do_not_block_the_next(
        self, tmp_path: Path
    ) -> None:
        result = run_script(tmp_path, "token_switch_during_plan")
        assert (result["button"], result["pending"]) == ("Start workload", "Start workload")

    def test_uninterrupted_start_approves_no_eviction(self, tmp_path: Path) -> None:
        result = run_script(tmp_path, "uninterrupted_start")
        plan, lease = result["calls"]
        assert (plan["path"], lease["path"]) == ("plan", "leases")
        assert plan["token"] == lease["token"]
        assert lease["body"]["approved_victims"] == []
        assert "Started big-1" in result["notices"]

    def test_changed_victims_are_confirmed_again(self, tmp_path: Path) -> None:
        result = run_script(tmp_path, "victims_appear_after_plan")
        assert result["first"]["open"]
        assert names(result["first"]) == ["small-1"]
        assert result["second"]["open"]
        assert names(result["second"]) == ["small-2"]
        approvals = [
            c["body"]["approved_victims"] for c in result["calls"] if c["path"] == "leases"
        ]
        assert approvals == [[], ["small-1"], ["small-2"]]

    def test_declining_changed_victims_sends_nothing_more(self, tmp_path: Path) -> None:
        result = run_script(tmp_path, "changed_victims_are_declined")
        assert [c["path"] for c in result["calls"]] == ["plan", "leases"] * 2 + ["plan"]

    def test_available_memory_is_never_rounded_up(self, tmp_path: Path) -> None:
        gib = 2**30
        amounts = {gib - 1: "0.99 GiB", gib: "1.00 GiB", 60 * gib: "60.00 GiB"}
        shown = run_script(tmp_path, "figures", json.dumps([*amounts, -1]))
        for amount, text in amounts.items():
            assert shown[str(amount)] == {"headroom": text, "bound": text, "free": text}
        assert shown["-1"]["bound"] == "\N{MINUS SIGN}0.01 GiB"


def test_gui_routes_stay_out_of_the_api_schema(tmp_path: Path) -> None:
    spec = create_app(ServerSettings(config=make_config(tmp_path), driver="fake")).openapi()
    assert not [path for path in spec["paths"] if path.startswith("/ui")]


def test_spacing_comes_from_the_scale() -> None:
    """Gaps, paddings and margins use ``--space-*``, so that the page keeps one rhythm."""
    _, _, base = web_text("style.css").partition("}\n")
    rules = base + web_text("fleet.css")
    found = re.findall(
        r"(?m)^\s*(?:(?:row-|column-)?gap|padding[a-z-]*|margin[a-z-]*):[^;]*;", rules
    )
    assert len(found) > 100
    assert [rule.strip() for rule in found if re.search(r"[0-9](?:rem|px|em)\b", rule)] == []
