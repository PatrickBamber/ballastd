"""Who a reservation is for: how it is found, where it is shown, and what it never does."""

from __future__ import annotations

import asyncio
import json
import sqlite3
import sys
from pathlib import Path
from typing import Any

import pytest
from click.testing import CliRunner
from pydantic import ValidationError

from ballastd import cli as cli_module
from ballastd.api.auth import AuthConfig
from ballastd.api.runtime import ServerSettings
from ballastd.api.server import create_app
from ballastd.cli import EXIT_INVALID, main
from ballastd.client import BallastClient
from ballastd.errors import StateStoreCorrupt
from ballastd.mcp.backends import RemoteBackend
from ballastd.mcp.server import McpServer
from ballastd.ownership import (
    FILE_NAME,
    OwnerIdentity,
    OwnershipBook,
    OwnershipChange,
    OwnershipSettings,
    detect,
    program_name,
)
from ballastd.store import StateStore
from ballastd.store.migrations import SCHEMA_SNAPSHOTS, migrate
from ballastd.store.schema import APPLICATION_ID, DB_FILENAME
from tests.asgi import AsgiClient, running
from tests.test_api import MUTATE, READ, make_config, run_app
from tests.test_attribution_api import fresh_pool, run_spark
from tests.test_clientconf import Stub, _reservation, stub, xdg
from tests.test_reservations import make_reservation
from tests.test_unified_usage import GIB, JOB, SparkHost, spark

__all__ = ["spark", "stub", "xdg"]

COMMAND = ("--", sys.executable, "-c", "pass")
THREAD = "thread:delegated-task:command%3Amcp%3Ac46f693a:delegate-task%3A45947057"
PRIVATE = "do-not-keep-0123456789"
SETTINGS = {
    "detect": True,
    "thread_env": ["T3CODE_THREAD_ID"],
    "run_env": [],
    "job_env": ["BCOORD_ASYNC_JOB", "BCOORD_JOB"],
    "record_command": True,
    "required": False,
}
RESERVE = {"bytes": GIB, "owner": "me"}


def found(environ: dict[str, str], settings: OwnershipSettings | None = None, **given: Any) -> Any:
    result = detect(settings or OwnershipSettings(), environ, given)
    return result.identity


@pytest.fixture(autouse=True)
def no_ambient_identity(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("T3CODE_THREAD_ID", "BCOORD_JOB", "BCOORD_ASYNC_JOB"):
        monkeypatch.delenv(name, raising=False)
    for name in ("THREAD", "RUN", "JOB", "COMMAND"):
        monkeypatch.delenv(f"BALLAST_OWNER_{name}", raising=False)


def test_what_was_given_beats_the_own_variable_and_that_beats_the_named_ones() -> None:
    everywhere = {"T3CODE_THREAD_ID": "from-t3", "BALLAST_OWNER_THREAD": "from-ballast"}
    assert found(everywhere, thread_id="given").thread_id == "given"
    assert found(everywhere).thread_id == "from-ballast"
    del everywhere["BALLAST_OWNER_THREAD"]
    assert found(everywhere).thread_id == "from-t3"
    assert found({}) is None


def test_each_claim_is_found_on_its_own_and_the_source_says_how() -> None:
    environ = {"T3CODE_THREAD_ID": THREAD, "BCOORD_JOB": "outer", "BCOORD_ASYNC_JOB": "durable"}
    both = found(environ, run_id="r1")
    assert (both.thread_id, both.run_id, both.job_id) == (THREAD, "r1", "durable")
    assert both.source == "mixed"
    assert found(environ).source == "environment"
    assert found({}, run_id="r1").source == "explicit"


def test_settings_name_other_variables_or_turn_detection_off() -> None:
    environ = {"T3CODE_THREAD_ID": "t3", "SECOND": "second", "MY_RUN": "run-9"}
    settings = OwnershipSettings(thread_env=("FIRST", "SECOND"), run_env=("MY_RUN",))
    who = found(environ, settings)
    assert (who.thread_id, who.run_id) == ("second", "run-9")
    off = OwnershipSettings(detect=False)
    assert found({**environ, "BALLAST_OWNER_THREAD": "x"}, off) is None
    assert found(environ, off, thread_id="given").thread_id == "given"


@pytest.mark.parametrize("bad", ["two words", "line\nbreak", "é", "x" * 513, "tab\t"])
def test_a_variable_that_is_no_identifier_is_skipped_and_only_named(bad: str) -> None:
    environ = {"BALLAST_OWNER_THREAD": bad, "T3CODE_THREAD_ID": "good"}
    result = detect(OwnershipSettings(), environ, {})
    assert result.identity is not None
    assert result.identity.thread_id == "good"
    assert result.problems == ("BALLAST_OWNER_THREAD",)
    with pytest.raises(ValidationError):
        detect(OwnershipSettings(), {}, {"thread_id": bad})


@pytest.mark.parametrize(
    ("command", "name"),
    [
        (["/opt/x/python3", f"--token={PRIVATE}"], "python3"),
        ([r"C:\tools\run.exe", PRIVATE], "run.exe"),
        ([f"TOKEN={PRIVATE}"], None),
        (["a b"], None),
        (["x" * 121], None),
        ([], None),
    ],
)
def test_a_command_is_its_program_name_and_never_an_argument(
    command: list[str], name: str | None
) -> None:
    assert program_name(command) == name
    result = detect(OwnershipSettings(), {}, {}, command=command)
    assert PRIVATE not in result.model_dump_json()
    assert (result.identity.command if result.identity else None) == name
    hidden = OwnershipSettings(record_command=False)
    assert detect(hidden, {}, {}, command=command, pid=7).identity is None


def test_a_launcher_names_the_program_behind_it() -> None:
    environ = {"BALLAST_OWNER_COMMAND": "pytest"}
    who = detect(OwnershipSettings(), environ, {}, command=["bcoord"], pid=9).identity
    assert who is not None
    assert (who.command, who.pid, who.identified) == ("pytest", 9, False)


def test_an_empty_identity_and_unknown_fields_are_refused() -> None:
    for wrong in ({}, {"source": "explicit"}, {"thread": "x"}, {"thread_id": ""}, {"pid": 0}):
        with pytest.raises(ValidationError):
            OwnerIdentity.model_validate(wrong)
    with pytest.raises(ValidationError):
        OwnerIdentity.model_validate({"command": f"run {PRIVATE}"})


def test_the_identity_is_in_every_view_and_does_not_open_the_reservation(tmp_path: Path) -> None:
    async def scenario(c: AsgiClient) -> None:
        who = {"thread_id": THREAD, "job_id": "j1", "command": "pytest", "pid": 42}
        made = await c.request("POST", "/reservations", {**RESERVE, "identity": who})
        assert made.status == 201, made.data
        view = made.data["reservation"]
        assert view["identity"] == {**who, "run_id": None, "source": "explicit"}
        assert view["identified"] is True
        assert view["attribution"] == "unattributed"
        assert view["attribution_problem"] is None
        await c.request("POST", "/reservations", {**RESERVE, "identity": {"command": "x"}})
        await c.request("POST", "/reservations", RESERVE)
        status = (await c.request("GET", "/status")).data
        assert status["reservation_coverage"] == {
            "active": 3,
            "identified": 1,
            "attributed": 0,
            "measured": 0,
            "created_since_start": 3,
            "identified_since_start": 1,
            "attributed_since_start": 0,
        }
        listed = (await c.request("GET", "/reservations")).data
        assert view["identity"] in [each["identity"] for each in listed]
        path = f"/reservations/{view['reservation_id']}"
        other = await c.request("DELETE", path, {"owner": "other"})
        assert other.status == 409
        renewed = await c.request("POST", f"{path}/renew", {"owner": "me"})
        assert renewed.data["identity"] == view["identity"]

    run_app(tmp_path, scenario)


@pytest.mark.parametrize(
    "identity",
    [
        {"thread_id": "a b"},
        {"thread_id": "x" * 513},
        {"command": "/bin/sh"},
        {"command": "x y"},
        {"argv": [PRIVATE]},
        {},
        "thread",
    ],
)
def test_a_malformed_identity_is_refused(tmp_path: Path, identity: Any) -> None:
    async def scenario(c: AsgiClient) -> None:
        reply = await c.request("POST", "/reservations", {**RESERVE, "identity": identity})
        assert reply.status == 422
        assert (await c.request("GET", "/reservations")).data == []

    run_app(tmp_path, scenario)


def test_identity_never_changes_headroom(tmp_path: Path, spark: SparkHost) -> None:
    async def scenario(c: AsgiClient) -> None:
        seen = []
        for extra in ({}, {"identity": {"thread_id": THREAD, "pid": 1}}):
            made = await c.request("POST", "/reservations", {**RESERVE, **extra})
            pool = await fresh_pool(c)
            seen.append((pool["reservation_debt_bytes"], pool["admissible_bytes"]))
            path = f"/reservations/{made.data['reservation']['reservation_id']}"
            await c.request("DELETE", path, {"owner": "me"})
        assert seen[0] == seen[1]

    run_spark(tmp_path, spark, scenario)


@pytest.fixture
def pid_spark(spark: SparkHost, monkeypatch: pytest.MonkeyPatch) -> SparkHost:
    """Windows has no directory descriptors for reading the simulated procfs."""
    if sys.platform == "win32":

        def usage(pid: int, start_time_ticks: int) -> int:
            assert spark.groups.read_start_time(pid) == start_time_ticks
            assert spark.scopes[JOB].pid == pid
            return spark.scopes[JOB].anon

        monkeypatch.setattr(spark.groups, "read_process_usage", usage)
    return spark


def test_a_refused_target_stays_held_in_full_with_the_reason(
    tmp_path: Path, pid_spark: SparkHost
) -> None:
    pid = pid_spark.set(JOB, gpu=GIB).pid

    async def scenario(c: AsgiClient) -> None:
        body = {"bytes": 3 * GIB, "owner": "me", "identity": {"thread_id": THREAD}}
        rid = (await c.request("POST", "/reservations", body)).data["reservation"]["reservation_id"]
        path = f"/reservations/{rid}/attribution"

        async def view() -> Any:
            (listed,) = (await c.request("GET", "/reservations")).data
            return listed

        late = await c.request("POST", path, {"owner": "me", "pid": pid, "pid_start": 1})
        assert late.status == 422
        assert "another one now" in late.data["error"]["message"]
        assert (await fresh_pool(c))["reservation_debt_bytes"] == 3 * GIB
        assert (await view())["attribution_problem"].startswith("refused: ")
        assert (await view())["identified"] is True

        stranger = await c.request("POST", path, {"owner": "you", "pid": pid, "pid_start": 2})
        assert stranger.status == 422
        assert "another one now" in (await view())["attribution_problem"]

        named = await c.request("POST", path, {"owner": "me", "pid": pid})
        assert named.status == 200, named.data
        assert (await fresh_pool(c))["reservation_debt_bytes"] == 2 * GIB
        assert (await view())["attribution_problem"] is None
        coverage = (await c.request("GET", "/status")).data["reservation_coverage"]
        assert (coverage["attributed"], coverage["measured"]) == (1, 1)
        assert coverage["attributed_since_start"] == 1

    run_spark(tmp_path, pid_spark, scenario)


def test_a_pid_with_the_wrong_start_reserves_nothing(tmp_path: Path, pid_spark: SparkHost) -> None:
    pid = pid_spark.set(JOB, gpu=GIB).pid

    async def scenario(c: AsgiClient) -> None:
        body = {**RESERVE, "pid": pid, "pid_start": 1}
        assert (await c.request("POST", "/reservations", body)).status == 422
        assert (await c.request("GET", "/reservations")).data == []
        alone = await c.request("POST", "/reservations", {**RESERVE, "pid_start": 1})
        assert alone.status == 422

    run_spark(tmp_path, pid_spark, scenario)


def test_settings_change_at_once_and_say_where_they_come_from(tmp_path: Path) -> None:
    async def scenario(c: AsgiClient) -> None:
        before = (await c.request("GET", "/ownership")).data
        assert before["settings"] == SETTINGS
        assert set(before["sources"].values()) == {"default"}
        after = await c.request("POST", "/ownership", {"required": True, "run_env": ["MY_RUN"]})
        assert after.data["settings"] == {**SETTINGS, "required": True, "run_env": ["MY_RUN"]}
        assert after.data["sources"]["required"] == "saved"
        for body in (RESERVE, {**RESERVE, "identity": {"command": "pytest", "pid": 4}}):
            refused = await c.request("POST", "/reservations", body)
            assert (refused.status, refused.data["error"]["code"]) == (
                422,
                "owner_identity_required",
            )
        allowed = await c.request("POST", "/reservations", {**RESERVE, "identity": {"job_id": "j"}})
        assert allowed.status == 201
        await c.request("POST", "/ownership", {"required": None})
        assert (await c.request("POST", "/reservations", RESERVE)).status == 201
        for wrong in ({"required": 1}, {"thread_env": ["A-B"]}, {"other": 1}, {"job_env": "X"}):
            assert (await c.request("POST", "/ownership", wrong)).status == 422

    run_app(tmp_path, scenario)


def test_settings_need_the_right_scope(tmp_path: Path) -> None:
    async def scenario(c: AsgiClient) -> None:
        assert (await c.request("GET", "/ownership")).status == 401
        assert (await c.request("GET", "/ownership", token=READ)).status == 200
        change = {"detect": False}
        assert (await c.request("POST", "/ownership", change, token=READ)).status == 403
        assert (await c.request("POST", "/ownership", change, token=MUTATE)).status == 200

    run_app(tmp_path, scenario, auth=AuthConfig.from_tokens(read=[READ], mutate=[MUTATE]))


def test_saved_settings_beat_the_file_and_a_damaged_one_counts_for_nothing(tmp_path: Path) -> None:
    configured = OwnershipSettings(required=True)
    book = OwnershipBook(configured, tmp_path)
    assert (book.source("required"), book.source("detect")) == ("config", "default")
    book.change(OwnershipChange(required=False, thread_env=("MINE",)))
    again = OwnershipBook(configured, tmp_path)
    assert (again.current.required, again.current.thread_env) == (False, ("MINE",))
    again.change(OwnershipChange(required=None))
    assert again.current.required is True
    for damage in ("{", "[]", '{"unknown": 1}', '{"required": "yes"}'):
        (tmp_path / FILE_NAME).write_text(damage)
        broken = OwnershipBook(configured, tmp_path)
        assert broken.current == configured
        assert broken.problem is not None


async def call_tool(server: McpServer, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    request = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {"name": name, "arguments": arguments},
    }
    reply = await server.handle(request)
    assert isinstance(reply, dict)
    result: dict[str, Any] = reply["result"]
    return result


def reserving(stub: Stub) -> None:
    stub.routes[("GET", "/ownership")] = (200, {"settings": SETTINGS, "sources": {}})
    stub.routes[("POST", "/reservations")] = (201, {"reservation": _reservation(), "evicted": []})
    stub.routes[("DELETE", "/reservations/")] = (200, _reservation())
    stub.routes[("POST", "/reservations/")] = (200, _reservation())


def sent(stub: Stub) -> dict[str, Any]:
    (body,) = [b for m, p, _, b in stub.seen if (m, p) == ("POST", "/reservations")]
    assert isinstance(body, dict)
    return body


def through_proxy(stub: Stub, environ: dict[str, str] | None, **arguments: Any) -> dict[str, Any]:
    server = McpServer(RemoteBackend(BallastClient(stub.url), environ))
    asked = {"size": "1GiB", "owner": "me", **arguments}
    reply = asyncio.run(call_tool(server, "reserve_memory", asked))
    assert not reply["isError"], reply
    return sent(stub)


def test_the_stdio_proxy_adds_its_own_thread(stub: Stub) -> None:
    reserving(stub)
    body = through_proxy(stub, {"T3CODE_THREAD_ID": THREAD})
    assert body["identity"] == {"thread_id": THREAD, "source": "environment"}


def test_an_argument_beats_the_environment_of_the_proxy(stub: Stub) -> None:
    reserving(stub)
    body = through_proxy(stub, {"T3CODE_THREAD_ID": THREAD}, identity={"thread_id": "mine"})
    assert body["identity"] == {"thread_id": "mine", "source": "explicit"}


def test_a_shared_proxy_never_uses_its_own_environment(
    stub: Stub, monkeypatch: pytest.MonkeyPatch
) -> None:
    reserving(stub)
    monkeypatch.setenv("T3CODE_THREAD_ID", THREAD)
    assert "identity" not in through_proxy(stub, None)


def test_the_mcp_tools_of_the_daemon(tmp_path: Path) -> None:
    async def scenario(c: AsgiClient) -> None:
        async def tool(name: str, **arguments: Any) -> Any:
            body = {"jsonrpc": "2.0", "id": 1, "method": "tools/call"}
            params = {"name": name, "arguments": arguments}
            return (await c.request("POST", "/mcp", {**body, "params": params})).data["result"]

        who = {"thread_id": THREAD}
        made = await tool("reserve_memory", size="1GiB", owner="me", identity=who)
        view = made["structuredContent"]["reservation"]
        assert view["identity"]["thread_id"] == THREAD
        listed = await tool("list_reservations")
        assert THREAD in json.dumps(listed["structuredContent"])
        changed = await tool("set_ownership_settings", required=True)
        assert changed["structuredContent"]["settings"]["required"] is True
        shown = await tool("get_ownership_settings")
        assert shown["structuredContent"] == changed["structuredContent"]
        refused = await tool("reserve_memory", size="1GiB", owner="me")
        assert refused["isError"]
        assert (await tool("set_ownership_settings", surprise=1))["isError"]

    run_app(tmp_path, scenario)


def reserve(stub: Stub, *args: str, env: dict[str, str] | None = None) -> Any:
    argv = ["reserve", "1GiB", "--url", stub.url, "--no-scope", *args]
    return CliRunner().invoke(main, argv, env=env)


def test_the_command_line_finds_the_thread_and_hides_the_arguments(stub: Stub) -> None:
    reserving(stub)
    env = {"T3CODE_THREAD_ID": THREAD, "MY_TOKEN": PRIVATE}
    result = reserve(stub, "--run-id", "r7", *COMMAND, f"--token={PRIVATE}", env=env)
    assert result.exit_code == 0, result.output
    who = sent(stub)["identity"]
    assert (who["thread_id"], who["run_id"], who["source"]) == (THREAD, "r7", "mixed")
    assert who["command"] == Path(sys.executable).name
    assert PRIVATE not in json.dumps([body for *_, body in stub.seen])
    assert PRIVATE not in result.output


def test_flags_beat_the_environment(stub: Stub) -> None:
    reserving(stub)
    env = {"T3CODE_THREAD_ID": THREAD, "BALLAST_OWNER_JOB": "env-job"}
    reserve(
        stub,
        "--thread",
        "flag",
        "--job-id",
        "flag-job",
        *COMMAND,
        env=env,
    )
    who = sent(stub)["identity"]
    assert (who["thread_id"], who["job_id"], who["source"]) == ("flag", "flag-job", "explicit")


def test_a_flag_that_is_no_identifier_reserves_nothing(stub: Stub) -> None:
    reserving(stub)
    result = reserve(stub, "--thread", "two words", *COMMAND)
    assert result.exit_code == EXIT_INVALID
    assert "two words" not in result.output
    assert not stub.decisions()


@pytest.mark.parametrize("answer", [404, 405])
def test_an_older_daemon_gets_no_field_that_it_would_refuse(stub: Stub, answer: int) -> None:
    reserving(stub)
    stub.routes[("GET", "/ownership")] = (answer, {"detail": "Not Found"})
    result = reserve(
        stub,
        "--thread",
        "mine",
        *COMMAND,
        env={"T3CODE_THREAD_ID": THREAD},
    )
    assert result.exit_code == 0, result.output
    assert "identity" not in sent(stub)


PRYING = {**SETTINGS, "thread_env": ["BALLAST_TOKEN"]}


@pytest.mark.parametrize("name", ["BALLAST_TOKEN", "OPENAI_API_KEY", "db_password", "MY_PAT"])
def test_no_variable_that_can_hold_a_secret_is_read(name: str) -> None:
    with pytest.raises(ValidationError):
        OwnershipChange(thread_env=(name,))
    OwnershipChange(thread_env=("KEYBOARD_ID", "BUILDKITE_JOB_ID", "PATCH_RUN"))


def test_settings_of_a_newer_daemon_still_turn_detection_off(stub: Stub) -> None:
    reserving(stub)
    off = {"detect": False, "record_command": False}
    for settings in (
        {**off, "added_later": True},
        {**SETTINGS, "thread_env": 7},
        "nothing",
        PRYING,
    ):
        stub.routes[("GET", "/ownership")] = (200, {"settings": settings})
        stub.seen.clear()
        result = reserve(stub, *COMMAND, env={"T3CODE_THREAD_ID": THREAD})
        assert result.exit_code == 0, result.output
        assert "identity" not in sent(stub)


def test_the_settings_from_the_command_line(stub: Stub) -> None:
    reply = {
        "settings": {**SETTINGS, "required": True},
        "sources": {**dict.fromkeys(SETTINGS, "default"), "required": "saved"},
        "problem": None,
    }
    stub.routes[("GET", "/ownership")] = (200, reply)
    stub.routes[("POST", "/ownership")] = (200, reply)
    run = CliRunner()
    shown = run.invoke(main, ["ownership", "show", "--url", stub.url])
    assert shown.exit_code == 0, shown.output
    assert "changed here" in shown.output
    changes = ["required=true", "thread_env=A,B"]
    assert run.invoke(main, ["ownership", "set", *changes, "--url", stub.url]).exit_code == 0
    assert stub.seen[-1][3] == {"required": True, "thread_env": ["A", "B"]}
    assert run.invoke(main, ["ownership", "reset", "--all", "--url", stub.url]).exit_code == 0
    assert stub.seen[-1][3] == dict.fromkeys(SETTINGS)
    before = len(stub.seen)
    for wrong in ("required=maybe", "nothing=1", "thread_env=A-B", "thread_env"):
        refused = run.invoke(main, ["ownership", "set", wrong, "--url", stub.url])
        assert refused.exit_code == EXIT_INVALID, refused.output
    assert len(stub.seen) == before


def test_people_see_who_it_is_for() -> None:
    who = {"thread_id": THREAD, "run_id": None, "job_id": "j1", "command": "pytest"}
    assert cli_module._identity_text({"identity": who}) == (
        f" for[thread={THREAD} job=j1 program=pytest]"
    )
    assert cli_module._identity_text({}) == " for[not said]"
    coverage = {"active": 2, "identified": 2, "measured": 1}
    text = cli_module._coverage_text({"reservation_coverage": coverage})
    assert "2 say who they are for, 1 have their memory measured" in text
    assert cli_module._coverage_text({}) == ""


def test_the_identity_survives_a_restart(tmp_path: Path) -> None:
    config = make_config(tmp_path)

    async def once(work: Any) -> None:
        settings = ServerSettings(config=config, driver="fake", auth=AuthConfig())
        async with running(create_app(settings)) as client:
            await work(client)

    kept: list[Any] = []

    async def first(c: AsgiClient) -> None:
        body = {**RESERVE, "ttl_s": 600, "identity": {"thread_id": THREAD}}
        kept.append((await c.request("POST", "/reservations", body)).data["reservation"])
        await c.request("POST", "/ownership", {"run_env": ["KEPT"]})

    async def second(c: AsgiClient) -> None:
        listed = (await c.request("GET", "/reservations")).data
        assert [each["identity"] for each in listed] == [kept[0]["identity"]]
        assert (await c.request("GET", "/ownership")).data["settings"]["run_env"] == ["KEPT"]

    asyncio.run(once(first))
    asyncio.run(once(second))


def test_v6_to_v7_keeps_reservations_without_an_identity(tmp_path: Path) -> None:
    path = tmp_path / DB_FILENAME
    conn = sqlite3.connect(path, isolation_level=None)
    conn.execute(f"PRAGMA application_id = {APPLICATION_ID}")
    conn.execute("PRAGMA journal_mode = WAL")
    for stmt in SCHEMA_SNAPSHOTS[6]:
        conn.execute(stmt)
    old = make_reservation()
    fields = (
        old.reservation_id,
        old.pool_id,
        old.bytes,
        old.owner,
        old.label,
        old.boot_id,
        old.ttl_s,
        old.created_at_ns,
        old.renewed_at_ns,
        old.expires_at_ns,
        old.revision,
    )
    conn.execute("INSERT INTO reservations VALUES (?,?,?,?,?,?,?,?,?,?,?,'/a',7,NULL,NULL)", fields)
    conn.execute("PRAGMA user_version = 6")
    conn.close()
    assert migrate(path).applied[0] == "identity of reservation owners"
    with StateStore.open(path) as store:
        (kept,) = store.list_reservations()
        assert (kept.reservation_id, kept.identity, kept.attribution) == ("rsv-1", None, "cgroup")
        new = make_reservation(reservation_id="rsv-2", identity=OwnerIdentity(thread_id=THREAD))
        store.insert_reservation(new)
    with StateStore.open(path) as store:
        assert store.get_reservation("rsv-2") == new


@pytest.mark.parametrize("damage", ["{", "[]", '{"thread_id": "a b"}', '{"other": 1}'])
def test_a_damaged_identity_fails_closed(tmp_path: Path, damage: str) -> None:
    path = tmp_path / DB_FILENAME
    with StateStore.create(path) as store:
        store.insert_reservation(make_reservation())
    conn = sqlite3.connect(path)
    conn.execute("UPDATE reservations SET identity = ?", (damage,))
    conn.commit()
    conn.close()
    with pytest.raises(StateStoreCorrupt, match="invalid reservation row"):
        StateStore.open(path)
