"""``ballast optimise``, end to end against a loopback server that reports its use like vLLM."""

from __future__ import annotations

import asyncio
import json
import subprocess
import sys
import threading
from collections.abc import Awaitable, Callable, Iterator
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest
from click.testing import CliRunner

from ballastd.api.auth import AuthConfig
from ballastd.api.runtime import ServerSettings
from ballastd.api.server import create_app
from ballastd.autosettings import AutoSettings
from ballastd.cli import main
from ballastd.client import ApiError, ApiResponse, BallastClient
from ballastd.errors import BallastError
from ballastd.idlepolicy import IdleWorkload
from ballastd.launchfingerprint import LaunchFingerprint
from ballastd.orchestrator import Orchestrator
from ballastd.orchestrator.optimise import Candidate, Optimiser
from ballastd.store.sqlite import CacheUse
from ballastd.workload import LaunchSpec
from tests.asgi import AsgiClient, running
from tests.test_dashboard_api import GIB, endings, parse, start, state, workload

READ, MUTATE = "r" * 24, "m" * 24
IDLE_AFTER = 0.3


@dataclass
class Server:
    """A model server whose figures the test sets."""

    url: str = ""
    active: int = 0
    tokens: int = 10
    works: bool = True
    extra: str = ""
    before_answer: Callable[[], None] = field(default=lambda: None)

    def metrics(self) -> bytes:
        return (
            f"vllm:num_requests_running {self.active}\nvllm:num_requests_waiting 0\n"
            f"vllm:generation_tokens_total {self.tokens}\nvllm:prompt_tokens_total {self.tokens}\n"
            f"{self.extra}"
        ).encode()


@pytest.fixture
def servers() -> Iterator[Callable[[], Server]]:
    listening: list[ThreadingHTTPServer] = []

    def launch() -> Server:
        server = Server()

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                server.before_answer()
                body = server.metrics()
                self.send_response(200 if server.works else 401)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *_: object) -> None:
                pass

        http = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=http.serve_forever, args=(0.02,), daemon=True).start()
        listening.append(http)
        server.url = f"http://127.0.0.1:{http.server_address[1]}"
        return server

    yield launch
    for http in listening:
        http.shutdown()
        http.server_close()


def briefly(monkeypatch: pytest.MonkeyPatch, lifetime_s: float) -> None:
    """Plans that end sooner than the settings allow."""
    ticket = Optimiser._ticket

    def soon(self: Optimiser, candidates: list[Candidate], now_ns: int) -> tuple[str, int]:
        allowed = self.settings
        values = {**allowed.model_dump(), "plan_lifetime_s": lifetime_s}
        self.settings = AutoSettings.model_construct(**values)
        try:
            return ticket(self, candidates, now_ns)
        finally:
            self.settings = allowed

    monkeypatch.setattr(Optimiser, "_ticket", soon)


def serve(
    tmp_path: Path,
    scenario: Callable[[AsgiClient], Awaitable[None]],
    models: dict[str, Server],
    *,
    policy: dict[str, Any] | None = None,
    policies: dict[str, Any] | None = None,
    auth: AuthConfig | None = None,
    optimise_policy: str = "recent-use",
    plain: tuple[str, ...] = (),
) -> None:
    specs = [
        *(workload(n, 4, metrics={"kind": "vllm", "url": s.url}) for n, s in models.items()),
        *(workload(name, 4) for name in plain),
    ]
    rules = {"idle_after_s": IDLE_AFTER, **(policy or {})}
    config = parse(
        tmp_path,
        *specs,
        policies={spec["name"]: rules for spec in specs} if policies is None else policies,
        daemon={"idle_after_s": IDLE_AFTER, "optimise_policy": optimise_policy},
    )

    async def run() -> None:
        settings = ServerSettings(config=config, driver="fake", auth=auth or AuthConfig())
        async with running(create_app(settings)) as client:
            await scenario(client)

    asyncio.run(run())


async def until_idle(c: AsgiClient, *workload_ids: str, token: str | None = None) -> None:
    for _ in range(100):
        found = await c.request("GET", "/status", token=token)
        idle = {w["workload_id"] for w in found.data["workloads"] if w["use"]["state"] == "idle"}
        if idle >= set(workload_ids):
            return
        await asyncio.sleep(0.05)
    raise AssertionError(f"never idle: {found.data['workloads']}")


async def ask(c: AsgiClient, path: str, body: object = None, token: str | None = None) -> Any:
    reply = await c.request("POST", f"/optimise/{path}", body, token=token)
    assert reply.status == 200, reply.data
    return reply.data


def test_an_idle_workload_is_planned_then_stopped_and_its_memory_is_free(
    tmp_path: Path, servers: Callable[[], Server]
) -> None:
    async def scenario(c: AsgiClient) -> None:
        idle, _ = await start(c, "idle")
        busy, _ = await start(c, "busy")
        await until_idle(c, idle)
        plan = await ask(c, "plan")
        assert [r["workload_id"] for r in plan["reclaim"]] == [idle]
        assert plan["frees"] == {"unified": 4 * GIB}
        assert plan["reclaim"][0]["idle_s"] >= IDLE_AFTER
        assert plan["kept"] == [{"workload_id": busy, "reason": "in use", "code": "in_use"}]
        before = await state(c)
        assert len(before["workloads"]) == 2
        done = await ask(c, "apply", {"plan_id": plan["plan_id"]})
        assert done == {"stopped": [idle], "skipped": [], "failed": []}
        after = await state(c)
        assert [w["workload_id"] for w in after["workloads"]] == [busy]
        gained = after["pools"][0]["headroom_bytes"] - before["pools"][0]["headroom_bytes"]
        assert gained == 4 * GIB
        assert (await endings(c))["idle"] == (idle, "evicted", "idle_reclaimed")

    model = servers()
    busy_model = servers()
    busy_model.active = 1
    serve(tmp_path, scenario, {"idle": model, "busy": busy_model})


def test_the_lease_of_an_idle_workload_says_so_and_nothing_cools(
    tmp_path: Path, servers: Callable[[], Server]
) -> None:
    async def scenario(c: AsgiClient) -> None:
        idle, _ = await start(c, "idle")
        (lease,) = (await c.request("GET", "/leases")).data
        await until_idle(c, idle)
        plan = await ask(c, "plan")
        assert (await ask(c, "apply", {"plan_id": plan["plan_id"]}))["stopped"] == [idle]
        body = {"owner": lease["owner"]}
        gone = await c.request("POST", f"/leases/{lease['lease_id']}/renew", body)
        assert gone.status == 410
        assert "retry-after" not in gone.headers
        assert gone.data["error"]["code"] == "lease_evicted"
        (facts,) = gone.data["error"]["details"]
        assert facts["reason"] == "idle_reclaimed"
        assert facts["evicted_for"] is None
        assert facts["retry_after_s"] is None

    serve(tmp_path, scenario, {"idle": servers()})


@pytest.mark.parametrize("change", ["running", "finished", "renewed", "silent"])
def test_what_was_used_since_the_plan_is_skipped(
    tmp_path: Path, servers: Callable[[], Server], change: str
) -> None:
    one, two = servers(), servers()

    async def scenario(c: AsgiClient) -> None:
        used, lease = await start(c, "used")
        idle, _ = await start(c, "idle")
        await until_idle(c, used, idle)
        plan = await ask(c, "plan")
        assert {r["workload_id"] for r in plan["reclaim"]} == {used, idle}
        match change:
            case "running":
                one.active = 1
            case "finished":
                one.tokens += 1
            case "silent":
                one.works = False
            case _:
                renewed = await c.request("POST", f"/leases/{lease}/renew", {"owner": "used-owner"})
                assert renewed.status == 200
        done = await ask(c, "apply", {"plan_id": plan["plan_id"]})
        assert done["stopped"] == [idle]
        silent = ("not known to be idle: its server did not answer", "unknown")
        reason, code = silent if change == "silent" else ("in use", "in_use")
        assert done["skipped"] == [{"workload_id": used, "reason": reason, "code": code}]
        assert [w["state"] for w in (await state(c))["workloads"]] == ["running"]

    serve(tmp_path, scenario, {"used": one, "idle": two})


def test_a_workload_used_since_the_plan_stays_even_if_it_is_idle_again(
    tmp_path: Path, servers: Callable[[], Server]
) -> None:
    async def scenario(c: AsgiClient) -> None:
        wid, lease = await start(c, "model")
        await until_idle(c, wid)
        plan = await ask(c, "plan")
        await c.request("POST", f"/leases/{lease}/renew", {"owner": "model-owner"})
        await asyncio.sleep(IDLE_AFTER + 0.05)
        done = await ask(c, "apply", {"plan_id": plan["plan_id"]})
        reason = "used since the plan"
        assert done["skipped"] == [{"workload_id": wid, "reason": reason, "code": "in_use"}]

    serve(tmp_path, scenario, {"model": servers()})


def test_the_answer_that_decides_is_asked_for_after_the_plan_is_applied(
    tmp_path: Path, servers: Callable[[], Server]
) -> None:
    """The request arrives while its figures are being read, as late as can be seen."""
    model = servers()

    async def scenario(c: AsgiClient) -> None:
        wid, _ = await start(c, "model")
        await until_idle(c, wid)
        plan = await ask(c, "plan")

        def request_arrives() -> None:
            model.active = 1

        model.before_answer = request_arrives
        done = await ask(c, "apply", {"plan_id": plan["plan_id"]})
        assert (done["stopped"], len(done["skipped"])) == ([], 1)

    serve(tmp_path, scenario, {"model": model})


@pytest.mark.parametrize(
    ("policy", "reason"),
    [
        ({"reclaim_idle": False}, "idle, but pinned (reclaim_idle = false)"),
        ({"evictable": False}, "idle, but pinned (evictable = false)"),
    ],
)
def test_a_protected_workload_is_shown_as_idle_but_never_offered(
    tmp_path: Path, servers: Callable[[], Server], policy: dict[str, Any], reason: str
) -> None:
    async def scenario(c: AsgiClient) -> None:
        wid, _ = await start(c, "model")
        await until_idle(c, wid)
        (shown,) = (await state(c))["workloads"]
        assert (shown["use"]["reclaimable"], shown["use"]["reason"]) == (False, reason)
        plan = await ask(c, "plan")
        assert (plan["plan_id"], plan["reclaim"]) == (None, [])
        assert plan["kept"] == [{"workload_id": wid, "reason": reason, "code": "pinned"}]

    serve(tmp_path, scenario, {"model": servers()}, policy=policy)


def test_without_any_policy_an_idle_workload_is_offered(
    tmp_path: Path, servers: Callable[[], Server]
) -> None:
    async def scenario(c: AsgiClient) -> None:
        free, _ = await start(c, "free")
        pinned, _ = await start(c, "pinned")
        await until_idle(c, free, pinned)
        profiles = (await c.request("GET", "/profiles")).data
        assert {p["name"]: p["reclaim_idle"] for p in profiles} == {"free": True, "pinned": False}
        plan = await ask(c, "plan")
        assert [r["workload_id"] for r in plan["reclaim"]] == [free]
        reason = "idle, but pinned (reclaim_idle = false)"
        assert plan["kept"] == [{"workload_id": pinned, "reason": reason, "code": "pinned"}]
        done = await ask(c, "apply", {"plan_id": plan["plan_id"]})
        assert done == {"stopped": [free], "skipped": [], "failed": []}
        assert [w["workload_id"] for w in (await state(c))["workloads"]] == [pinned]

    policies = {"pinned": {"reclaim_idle": False}}
    serve(tmp_path, scenario, {"free": servers(), "pinned": servers()}, policies=policies)


def test_what_was_used_several_times_lately_is_not_offered(
    tmp_path: Path, servers: Callable[[], Server], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("ballastd.usage._APART_NS", 0)
    often, once = servers(), servers()

    async def scenario(c: AsgiClient) -> None:
        recurring, _ = await start(c, "often")
        rare, _ = await start(c, "once")
        await until_idle(c, recurring, rare)
        plan = await ask(c, "plan")
        assert {r["workload_id"] for r in plan["reclaim"]} == {recurring, rare}
        once.tokens += 1
        for _ in range(3):
            often.tokens += 1
            await asyncio.sleep(0.25)
        await until_idle(c, recurring, rare)
        reason = "idle, but recently active: used 3 times in the last 60 min"
        uses = {w["workload_id"]: w["use"] for w in (await state(c))["workloads"]}
        assert (uses[recurring]["reclaimable"], uses[recurring]["reason"]) == (False, reason)
        plan = await ask(c, "plan")
        assert [r["workload_id"] for r in plan["reclaim"]] == [rare]
        assert plan["kept"] == [
            {"workload_id": recurring, "reason": reason, "code": "recently_used"}
        ]

    serve(tmp_path, scenario, {"often": often, "once": once})


def test_optimise_can_be_switched_off(tmp_path: Path, servers: Callable[[], Server]) -> None:
    async def scenario(c: AsgiClient) -> None:
        wid, _ = await start(c, "model")
        await until_idle(c, wid)
        plan = await ask(c, "plan")
        assert (plan["plan_id"], plan["reclaim"]) == (None, [])
        assert "Optimise is off" in plan["kept"][0]["reason"]

    serve(tmp_path, scenario, {"model": servers()}, optimise_policy="off")


class OfferAll:
    """Another policy, as wrong as it can be: it holds nothing back."""

    def __init__(self) -> None:
        self.asked: list[str] = []

    def keep(self, workload: IdleWorkload) -> str | None:
        self.asked.append(workload.spec_name)
        return None


def test_another_policy_is_never_asked_about_what_is_in_use_unknown_or_pinned(
    tmp_path: Path, servers: Callable[[], Server], monkeypatch: pytest.MonkeyPatch
) -> None:
    policy = OfferAll()
    monkeypatch.setattr("ballastd.api.runtime.POLICIES", {"recent-use": policy})
    busy = servers()
    busy.active = 1

    async def scenario(c: AsgiClient) -> None:
        ids = {name: (await start(c, name))[0] for name in ("idle", "busy", "pinned", "plain")}
        await until_idle(c, ids["idle"], ids["pinned"])
        plan = await ask(c, "plan")
        assert [r["workload_id"] for r in plan["reclaim"]] == [ids["idle"]]
        assert set(policy.asked) == {"idle"}

    models = {"idle": servers(), "busy": busy, "pinned": servers()}
    policies = {"pinned": {"reclaim_idle": False}}
    serve(tmp_path, scenario, models, policies=policies, plain=("plain",))


def test_without_a_signal_a_workload_is_unknown_and_stays(tmp_path: Path) -> None:
    async def scenario(c: AsgiClient) -> None:
        wid, _ = await start(c, "plain")
        await asyncio.sleep(2 * IDLE_AFTER)
        (shown,) = (await state(c))["workloads"]
        assert (shown["use"]["state"], shown["use"]["last_used_s"]) == ("unknown", None)
        plan = await ask(c, "plan")
        assert plan["plan_id"] is None
        assert [k["workload_id"] for k in plan["kept"]] == [wid]

    serve(tmp_path, scenario, {}, plain=("plain",))


def test_a_plan_is_applied_once_and_not_to_a_successor(
    tmp_path: Path, servers: Callable[[], Server]
) -> None:
    async def scenario(c: AsgiClient) -> None:
        wid, _ = await start(c, "model")
        await until_idle(c, wid)
        first = await ask(c, "plan")
        assert (await ask(c, "plan"))["plan_id"] == first["plan_id"]
        both = await asyncio.gather(
            *(c.request("POST", "/optimise/apply", {"plan_id": first["plan_id"]}) for _ in "12")
        )
        assert sorted(reply.status for reply in both) == [200, 404]
        second, lease = await start(c, "model")
        await until_idle(c, second)
        plan = await ask(c, "plan")
        await c.request("DELETE", f"/leases/{lease}", {"owner": "model-owner"})
        successor, _ = await start(c, "model")
        await until_idle(c, successor)
        done = await ask(c, "apply", {"plan_id": plan["plan_id"]})
        assert done["stopped"] == []
        assert [s["workload_id"] for s in done["skipped"]] == [second]
        assert [w["workload_id"] for w in (await state(c))["workloads"]] == [successor]
        unknown = await c.request("POST", "/optimise/apply", {"plan_id": "opt-nothing"})
        assert (unknown.status, unknown.data["error"]["code"]) == (404, "unknown_plan")

    serve(tmp_path, scenario, {"model": servers()})


def test_a_read_token_sees_the_plan_but_cannot_apply_it(
    tmp_path: Path, servers: Callable[[], Server]
) -> None:
    async def scenario(c: AsgiClient) -> None:
        body = {"workload": "model", "owner": "somebody"}
        started = await c.request("POST", "/leases", body, token=MUTATE)
        await until_idle(c, started.data["workload_id"], token=READ)
        plan = await ask(c, "plan", token=READ)
        order = {"plan_id": plan["plan_id"]}
        assert (await c.request("POST", "/optimise/plan")).status == 401
        assert (await c.request("POST", "/optimise/apply", order, token=READ)).status == 403
        assert (
            await c.request("POST", "/optimise/apply", {**order, "x": 1}, token=MUTATE)
        ).status == 422
        assert len((await ask(c, "apply", order, token=MUTATE))["stopped"]) == 1

    auth = AuthConfig(read_tokens=(READ.encode(),), mutate_tokens=(MUTATE.encode(),))
    serve(tmp_path, scenario, {"model": servers()}, auth=auth)


@pytest.mark.parametrize("policies", [{}, {"model": {"evictable": True}}])
def test_an_idle_workload_is_offered_unless_its_policy_pins_it(
    tmp_path: Path, servers: Callable[[], Server], policies: dict[str, Any]
) -> None:
    async def scenario(c: AsgiClient) -> None:
        wid, _ = await start(c, "model")
        await until_idle(c, wid)
        plan = await ask(c, "plan")
        assert ([r["workload_id"] for r in plan["reclaim"]], plan["kept"]) == ([wid], [])

    serve(tmp_path, scenario, {"model": servers()}, policies=policies)


@pytest.mark.parametrize(
    ("change", "reason"),
    [
        (("closing", property(lambda _: True)), "the daemon is draining or stopping"),
        (("is_busy", lambda *_: True), "it is no longer running"),
    ],
)
def test_nothing_is_stopped_while_the_daemon_ends_or_the_workload_changes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    servers: Callable[[], Server],
    change: tuple[str, object],
    reason: str,
) -> None:
    async def scenario(c: AsgiClient) -> None:
        wid, _ = await start(c, "model")
        await until_idle(c, wid)
        plan = await ask(c, "plan")
        with monkeypatch.context() as patched:
            patched.setattr(Orchestrator, *change)
            done = await ask(c, "apply", {"plan_id": plan["plan_id"]})
        assert done["skipped"] == [{"workload_id": wid, "reason": reason, "code": "busy"}]

    serve(tmp_path, scenario, {"model": servers()})


def test_an_old_plan_cannot_be_applied(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, servers: Callable[[], Server]
) -> None:
    briefly(monkeypatch, 0.05)

    async def scenario(c: AsgiClient) -> None:
        wid, _ = await start(c, "model")
        await until_idle(c, wid)
        order = {"plan_id": (await ask(c, "plan"))["plan_id"]}
        await asyncio.sleep(0.1)
        assert (await c.request("POST", "/optimise/apply", order)).status == 404
        assert len((await state(c))["workloads"]) == 1

    serve(tmp_path, scenario, {"model": servers()})


def test_asking_again_does_not_prolong_a_plan(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, servers: Callable[[], Server]
) -> None:
    briefly(monkeypatch, 1.0)

    async def scenario(c: AsgiClient) -> None:
        wid, _ = await start(c, "model")
        await until_idle(c, wid)
        first = await ask(c, "plan")
        await asyncio.sleep(0.2)
        again = await ask(c, "plan")
        assert again["plan_id"] == first["plan_id"]
        # The clock of Windows ticks every 15.6 ms, so 0.2 s of sleep can measure a little less.
        assert again["expires_in_s"] <= first["expires_in_s"] - 0.15
        await asyncio.sleep(0.4)
        later = await ask(c, "plan")
        assert later["plan_id"] != first["plan_id"]
        await asyncio.sleep(0.5)
        expired, valid = [
            await c.request("POST", "/optimise/apply", {"plan_id": p["plan_id"]})
            for p in (first, later)
        ]
        assert (expired.status, valid.status) == (404, 200)

    serve(tmp_path, scenario, {"model": servers()})


PLAN = {
    "plan_id": "opt-1",
    "reclaim": [
        {
            "workload_id": "model-1",
            "owner": "team",
            "idle_s": 1800.0,
            "frees": {"vram": 20 * GIB},
            "dependants": ["app-1"],
        }
    ],
    "kept": [{"workload_id": "busy-1", "reason": "in use"}],
    "frees": {"vram": 20 * GIB},
    "expires_in_s": 300.0,
}


@pytest.mark.parametrize(
    ("arguments", "answer", "applied", "code"),
    [
        ([], "y\n", True, 0),
        ([], "n\n", False, 1),
        ([], "", False, 1),
        ([], "\n", False, 1),
        (["--yes"], "", True, 0),
        (["--dry-run"], "y\n", False, 0),
        (["--json"], "y\n", False, 0),
        (["--json", "--yes"], "", True, 0),
        (["--dry-run", "--yes"], "", False, 2),
    ],
)
def test_the_command_applies_only_what_was_confirmed(
    monkeypatch: pytest.MonkeyPatch, arguments: list[str], answer: str, *, applied: bool, code: int
) -> None:
    calls = []

    def call(_: BallastClient, method: str, path: str, body: Any = None) -> Any:
        calls.append((method, path, body))
        done = {"stopped": ["model-1"], "skipped": [], "failed": []}
        return PLAN if path == "/optimise/plan" else done

    monkeypatch.setattr(BallastClient, "call", call)
    url = ["--url", "http://127.0.0.1:9"]
    result = CliRunner().invoke(main, ["optimise", *url, *arguments], input=answer)
    assert result.exit_code == code, result.output
    order = ("POST", "/optimise/apply", {"plan_id": "opt-1"})
    assert (order in calls) is applied
    if code == 2:
        return
    if "--json" in arguments:
        shown = json.loads(result.output)
        assert (shown["plan"], shown["result"] is not None) == (PLAN, applied)
    else:
        assert (
            "evict model-1 (held by team, idle for 30 min): frees 20.00GiB of vram" in result.output
        )
        assert "used by: app-1" in result.output
        assert "keep  busy-1: in use" in result.output


URL = ["--url", "http://127.0.0.1:9"]


def test_a_release_that_failed_is_an_error(monkeypatch: pytest.MonkeyPatch) -> None:
    done = {
        "stopped": [],
        "skipped": [],
        "failed": [{"workload_id": "model-1", "reason": "unproven"}],
    }
    monkeypatch.setattr(
        BallastClient, "call", lambda *args: PLAN if args[2] == "/optimise/plan" else done
    )
    result = CliRunner().invoke(main, ["optimise", *URL, "--yes"])
    assert result.exit_code == 1
    assert "NOT RELEASED model-1: unproven" in result.output


def test_an_older_daemon_is_named_as_the_reason(monkeypatch: pytest.MonkeyPatch) -> None:
    def call(*_: object) -> Any:
        raise ApiError(ApiResponse(404, {"error": {"code": "not_found", "message": "Not Found"}}))

    monkeypatch.setattr(BallastClient, "call", call)
    result = CliRunner().invoke(main, ["optimise", *URL])
    assert result.exit_code == 4
    assert "older than 0.4.0" in result.output


@pytest.mark.parametrize(("arguments", "used"), [(["--dry-run"], READ), ([], MUTATE)])
def test_a_dry_run_needs_only_the_read_token(
    monkeypatch: pytest.MonkeyPatch, arguments: list[str], used: str
) -> None:
    monkeypatch.setenv("BALLASTD_READ_TOKEN", READ)
    monkeypatch.setenv("BALLASTD_MUTATE_TOKEN", MUTATE)
    seen = []

    def call(client: BallastClient, *_: object) -> Any:
        seen.append(client._token)
        return {**PLAN, "plan_id": None, "reclaim": []}

    monkeypatch.setattr(BallastClient, "call", call)
    result = CliRunner().invoke(main, ["optimise", *URL, *arguments])
    assert (result.exit_code, seen) == (0, [used])
    assert used not in result.output


def test_without_standard_input_it_names_the_options() -> None:
    code = (
        "import sys; sys.stdin = None\n"
        "from ballastd.client import BallastClient\n"
        "from ballastd.cli import main\n"
        f"BallastClient.call = lambda *_: {PLAN!r}\n"
        f"main(['optimise', *{URL!r}])\n"
    )
    done = subprocess.run(  # noqa: S603
        [sys.executable, "-c", code], capture_output=True, text=True, check=False
    )
    assert done.returncode == 2
    assert "--yes" in done.stderr


def test_auto_mode_is_strict_and_requires_control(tmp_path: Path) -> None:
    async def scenario(c: AsgiClient) -> None:
        path = "/optimise/auto"
        body = {"mode": "balanced"}
        assert (await c.request("POST", path, body, token=READ)).status == 403
        for invalid in ({"mode": "always"}, {**body, "extra": True}):
            assert (await c.request("POST", path, invalid, token=MUTATE)).status == 422
        assert await ask(c, "auto", body, token=MUTATE) == body
        assert (await c.request("GET", "/status", token=READ)).data["auto_optimise"] == "balanced"

    serve(
        tmp_path,
        scenario,
        {},
        auth=AuthConfig(read_tokens=(READ.encode(),), mutate_tokens=(MUTATE.encode(),)),
        plain=("plain",),
    )


def test_auto_only_reclaims_under_sustained_pressure(
    tmp_path: Path, servers: Callable[[], Server], monkeypatch: pytest.MonkeyPatch
) -> None:
    async def scenario(c: AsgiClient) -> None:
        first, _ = await start(c, "one")
        second, _ = await start(c, "two")
        await until_idle(c, first, second)
        assert (await state(c))["auto_optimise"] == "off"
        await ask(c, "auto", {"mode": "balanced"})
        response = await c.request(
            "POST", "/reservations", {"owner": "test", "bytes": 43 * GIB, "ttl_s": 60}
        )
        assert response.status == 201
        opt = c.app.state.runtime.optimiser
        await opt.automatic()
        assert len((await state(c))["workloads"]) == 2
        await ask(c, "auto", {"mode": "aggressive"})
        opt.sample_pressure()
        await opt.automatic()
        assert len((await state(c))["workloads"]) == 2
        monkeypatch.setattr(AutoSettings, "pressure_s", lambda *_: 0.0)
        opt.sample_pressure()
        await opt.automatic()
        opt.sample_pressure()
        await opt.automatic()
        after = await state(c)
        assert len(after["workloads"]) == 1
        assert "verified" in after["auto_history"][0]
        await ask(c, "auto", {"mode": "off"})
        await opt.automatic()
        assert len((await state(c))["workloads"]) == 1

    serve(tmp_path, scenario, {"one": servers(), "two": servers()})


@pytest.mark.parametrize("change", ["active", "unknown", "disabled", "recovered"])
def test_auto_checks_activity_and_pressure_again(
    tmp_path: Path, servers: Callable[[], Server], monkeypatch: pytest.MonkeyPatch, change: str
) -> None:
    model = servers()

    async def scenario(c: AsgiClient) -> None:
        wid, _ = await start(c, "model")
        await until_idle(c, wid)
        res = await c.request(
            "POST", "/reservations", {"owner": "test", "bytes": 52 * GIB, "ttl_s": 60}
        )
        assert res.status == 201
        opt = c.app.state.runtime.optimiser
        opt.set_auto("balanced")
        monkeypatch.setattr(AutoSettings, "pressure_s", lambda *_: 0.0)
        opt.sample_pressure()
        original = opt._observe
        called = False

        async def observe(*args: Any) -> int:
            nonlocal called
            called = True
            if change == "active":
                model.active = 1
            if change == "unknown":
                model.works = False
            if change == "disabled":
                opt.set_auto("off")
                opt.set_auto("balanced")
            if change == "recovered":
                rid = res.data["reservation"]["reservation_id"]
                assert (
                    await c.request("DELETE", f"/reservations/{rid}", {"owner": "test"})
                ).status == 200
            return int(await original(*args))

        monkeypatch.setattr(opt, "_observe", observe)
        await opt.automatic()
        assert called
        assert (await state(c))["workloads"][0]["workload_id"] == wid

    serve(tmp_path, scenario, {"model": model})


def test_auto_honours_disabled_policy(tmp_path: Path) -> None:
    async def scenario(c: AsgiClient) -> None:
        assert (await c.request("POST", "/optimise/auto", {"mode": "balanced"})).status == 409
        assert (await state(c))["auto_optimise"] == "off"

    serve(tmp_path, scenario, {}, plain=("plain",), optimise_policy="off")


def test_cache_advice_needs_the_launch_the_workload_was_started_with(
    tmp_path: Path, servers: Callable[[], Server], monkeypatch: pytest.MonkeyPatch
) -> None:
    model = servers()
    model.extra = (
        "vllm:kv_cache_usage_perc 0.01\n"
        'vllm:cache_config_info{engine="0",kv_cache_max_concurrency="5.0",'
        f'kv_cache_memory_bytes="{10 * GIB}",num_gpu_blocks="640"}} 1.0\n'
    )
    options = {
        "--kv-cache-memory-bytes": "10G",
        "--max-model-len": "4096",
        "--gpu-memory-utilization": "0.5",
        "--port": "8000",
    }

    def argv(changed: dict[str, str]) -> list[str]:
        words = [word for option in {**options, **changed}.items() for word in option]
        return ["vllm", "serve", "org/model", *words]

    metrics = {"kind": "vllm", "url": model.url}
    specs = workload("llm", 16, metrics=metrics, launch={"argv": argv({})})
    config = parse(tmp_path, specs, daemon={"idle_after_s": IDLE_AFTER})

    async def run() -> None:
        app = create_app(ServerSettings(config=config, driver="fake"))
        async with running(app) as c:
            orch = app.state.runtime.orchestrator
            started = orch.spec("llm")
            orch.store.keep_cache_use(
                CacheUse(
                    spec_name="llm",
                    launch=LaunchFingerprint.of(started.launch),
                    reserved_bytes=10 * GIB,
                    conversation_bytes=2 * GIB,
                    peak_bytes=GIB // 4,
                    watched_ns=90_000 * 10**9,
                    busy_readings=500,
                )
            )
            await start(c, "llm")

            async def advised() -> bool:
                plan = await ask(c, "plan")
                return "kv_cache" in {a["kind"] for a in plan["advice"]}

            for _ in range(100):
                if await advised():
                    break
                await asyncio.sleep(0.05)
            assert await advised()
            for flag, value, expected in (
                ("--port", "9000", True),
                ("--max-model-len", "8192", False),
                ("--gpu-memory-utilization", "0.6", False),
                ("--kv-cache-dtype", "fp8", False),
            ):
                launch = LaunchSpec(argv=tuple(argv({flag: value})))
                changed = started.model_copy(update={"launch": launch})
                monkeypatch.setattr(orch, "spec", lambda _, found=changed: found)
                assert await advised() is expected, flag

    asyncio.run(run())


def test_a_server_that_just_started_is_read_before_the_idle_interval(
    tmp_path: Path, servers: Callable[[], Server]
) -> None:
    model = servers()
    model.active = 1
    config = parse(
        tmp_path,
        workload("llm", 4, metrics={"kind": "vllm", "url": model.url}),
    )
    config = config.model_copy(
        update={"daemon": config.daemon.model_copy(update={"idle_after_s": 900.0})}
    )

    async def scenario() -> None:
        async with running(create_app(ServerSettings(config=config, driver="fake"))) as client:
            await start(client, "llm")
            assert client.app.state.runtime.optimiser.interval_s == 15.0
            began = asyncio.get_running_loop().time()
            while True:
                (shown,) = (await state(client))["workloads"]
                if shown["use"]["state"] == "in_use":
                    break
                assert asyncio.get_running_loop().time() - began < 2.0, shown["use"]
                await asyncio.sleep(0.05)

    asyncio.run(scenario())


def test_the_reading_goes_on_after_one_error_between_two_readings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = parse(tmp_path, workload("llm", 4))
    config = config.model_copy(
        update={"daemon": config.daemon.model_copy(update={"idle_after_s": 0.4})}
    )

    async def scenario() -> None:
        async with running(create_app(ServerSettings(config=config, driver="fake"))) as client:
            optimiser = client.app.state.runtime.optimiser
            read, failed = asyncio.Event(), asyncio.Event()
            asked = optimiser.awaiting_first_reading

            async def observe() -> None:
                if failed.is_set():
                    read.set()

            def awaiting() -> bool:
                if not failed.is_set():
                    failed.set()
                    raise BallastError("the store did not answer")
                return bool(asked())

            monkeypatch.setattr(optimiser, "observe", observe)
            monkeypatch.setattr(optimiser, "awaiting_first_reading", awaiting)
            await asyncio.wait_for(read.wait(), 5)

    asyncio.run(scenario())


def test_a_reading_that_always_fails_is_not_repeated_without_a_pause(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = parse(tmp_path, workload("llm", 4))

    async def scenario() -> None:
        async with running(create_app(ServerSettings(config=config, driver="fake"))) as client:
            optimiser = client.app.state.runtime.optimiser
            tries = 0

            async def observe() -> None:
                nonlocal tries
                tries += 1
                if tries > 50:
                    await asyncio.sleep(1)
                raise BallastError("the store did not answer")

            optimiser.interval_s = 0.2
            monkeypatch.setattr(optimiser, "observe", observe)
            monkeypatch.setattr(optimiser, "awaiting_first_reading", lambda: True)
            await asyncio.sleep(1.1)
            assert 1 <= tries <= 10

    asyncio.run(scenario())
