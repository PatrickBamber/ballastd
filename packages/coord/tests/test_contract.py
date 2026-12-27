"""What any harness can rely on: the command ``bcoord`` and ``bcoord mcp``, from outside only."""

from __future__ import annotations

import json
import os
import queue
import re
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import suppress
from pathlib import Path
from typing import IO, Any

import pytest

from conftest import OLD_JOBS

BCOORD = [sys.executable, "-m", "ballastd_coord"]
THREAD = "agent-7:run%3A1"
DEADLINE_S = 30.0


def until(condition: Callable[[], bool]) -> None:
    deadline = time.monotonic() + DEADLINE_S
    while not condition():
        assert time.monotonic() < deadline
        time.sleep(0.05)


class Outside:
    def __init__(self, root: Path) -> None:
        self.root = root
        self.work = root / "work"
        self.bin = root / "bin"
        self.work.mkdir()
        self.bin.mkdir()
        self.env = {
            "HOME": str(root),
            "PATH": f"{self.bin}:{os.environ['PATH']}",
            "LANG": os.environ.get("LANG", "C.UTF-8"),
        }
        assert not [name for name in self.env if name.startswith("T3")]
        self.script("ballast", "#!/bin/sh\nexit 3\n")
        self.calls = root / "harness.calls"
        self.harness = self.recorder("fake-harness", self.calls)

    def script(self, name: str, text: str) -> Path:
        path = self.bin / name
        path.write_text(text)
        path.chmod(0o755)
        return path

    def recorder(self, name: str, log: Path) -> Path:
        return self.script(
            name,
            f"#!{sys.executable}\n"
            "import json, sys\n"
            f"with open({str(log)!r}, 'a') as log:\n"
            "    log.write(json.dumps(sys.argv[1:]) + '\\n')\n",
        )

    def recorded(self, log: Path | None = None) -> list[list[str]]:
        path = log or self.calls
        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []

    def run(self, *arguments: str, **more: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [*BCOORD, *arguments],
            env=self.env | more,
            cwd=self.work,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )

    def ok(self, *arguments: str, **more: str) -> str:
        done = self.run(*arguments, **more)
        assert done.returncode == 0, done.stderr
        return done.stdout

    def set(self, key: str, value: str) -> None:
        self.ok("config", "set", f"jobs.{key}", value)

    def submit(self, *arguments: str, **more: str) -> str:
        found = self.ok("submit", *arguments, **more)
        assert re.fullmatch(r"[0-9a-f]{32}\n", found), found
        return found.strip()

    def record(self, job: str) -> dict[str, Any]:
        found = json.loads(self.ok("status", job, "--json"))
        assert isinstance(found, dict)
        return found

    def told(self, job: str, ways: int) -> dict[str, Any]:
        """The record, once the job ended and that many ways were tried."""
        self.run("wait", job, "--timeout", "30")
        until(lambda: len(self.record(job)["notifications"]) >= ways)
        return self.record(job)

    def gated(self, *options: str) -> tuple[str, Path]:
        gate = self.root / f"gate-{time.monotonic_ns()}"
        script = 'while [ ! -e "$0" ]; do sleep 0.05; done'
        return self.submit(*options, "--", "sh", "-c", script, str(gate)), gate

    def end_all(self) -> None:
        for each in json.loads(self.run("jobs", "--json").stdout or "[]"):
            if each["state"] in ("queued", "running"):
                self.run("cancel", each["id"], "--force")
                self.run("wait", each["id"], "--timeout", "30")


@pytest.fixture
def outside(tmp_path: Path) -> Iterator[Outside]:
    made = Outside(tmp_path)
    yield made
    made.end_all()


@pytest.fixture
def enabled(outside: Outside) -> Outside:
    outside.ok("enable")
    return outside


def message_of(job: str, name: str, result: str = "succeeded, exit code 0") -> str:
    return (
        rf"bcoord job {job} \({re.escape(name)}\) ended: {result}, \d+ s after it was submitted\. "
        rf"Its output: bcoord output {job}"
    )


def test_a_job_is_submitted_listed_waited_for_and_read(enabled: Outside) -> None:
    job, gate = enabled.gated("--thread", THREAD, "--label", "gated")
    late = enabled.run("wait", job, "--timeout", "0.2")
    assert late.returncode == 124
    assert "goes on" in late.stderr
    assert job in enabled.ok("jobs")
    assert f"for thread {THREAD}" in enabled.ok("status")
    assert job in enabled.ok("status", job)
    other = enabled.submit("--", "sh", "-c", "echo first; echo last; exit 7")
    assert enabled.run("wait", other).returncode == 7
    mine = json.loads(enabled.ok("jobs", "--thread", THREAD, "--json"))
    assert [each["id"] for each in mine] == [job]
    everything = json.loads(enabled.ok("jobs", "--json"))
    assert {each["id"] for each in everything} == {job, other}
    gate.touch()
    assert enabled.run("wait", job).returncode == 0
    assert enabled.record(job)["state"] == "succeeded"
    assert enabled.ok("output", other) == "first\nlast\n"
    assert enabled.ok("output", other, "--bytes", "5") == "last\n"


def test_only_its_thread_cancels_a_job_without_force(enabled: Outside) -> None:
    job, _ = enabled.gated("--thread", THREAD)
    for arguments in ((), ("--thread", "another")):
        refused = enabled.run("cancel", job, *arguments)
        assert refused.returncode == 2
        assert "--force" in refused.stderr
        assert not enabled.record(job)["cancel_requested"]
    enabled.ok("cancel", job, "--thread", THREAD)
    assert enabled.told(job, 0)["state"] == "cancelled"


def test_a_generic_command_wakes_with_places_filled_and_nothing_read_by_a_shell(
    enabled: Outside,
) -> None:
    enabled.set(
        "wake_command",
        f"{enabled.harness} send '; touch pwned-a' '$(touch pwned-b)' "
        "{thread} --to={thread} {id} {message}",
    )
    enabled.set("thread_env", "MY_AGENT")
    label = "$(touch pwned-c);`touch pwned-d` {thread} {id}"
    job = enabled.submit("--wake", "--label", label, "--", "true", MY_AGENT=THREAD)
    found = enabled.told(job, 1)
    assert found["wake"] is True
    assert found["notifications"][0]["delivered"], found["notifications"]
    (argv,) = enabled.recorded()
    assert argv[:-1] == [
        "send",
        "; touch pwned-a",
        "$(touch pwned-b)",
        THREAD,
        f"--to={THREAD}",
        job,
    ]
    assert re.fullmatch(message_of(job, label), argv[-1]), argv[-1]
    assert not list(enabled.root.rglob("pwned*"))


def test_a_command_without_the_thread_place_wakes_without_a_thread(enabled: Outside) -> None:
    enabled.set("wake_command", f"{enabled.harness} done={{id}}")
    job = enabled.submit("--wake", "--", "true")
    enabled.told(job, 1)
    assert enabled.recorded() == [[f"done={job}"]]


def test_a_notify_command_is_told_without_a_shell(enabled: Outside) -> None:
    job = enabled.submit("--notify", f"{enabled.harness} 'ended $HOME' {{id}}", "--", "true")
    found = enabled.told(job, 1)
    assert [each["way"] for each in found["notifications"]] == ["command"]
    assert enabled.recorded() == [["ended $HOME", "{id}"]]


@pytest.mark.parametrize(
    ("settings", "thread", "why"),
    [
        pytest.param(None, THREAD, "no harness is set up", id="no configuration file"),
        pytest.param({}, THREAD, "no harness is set up", id="no harness"),
        pytest.param(
            {"harness": "nonsense", "wake_command": "{fake} {thread}"},
            THREAD,
            "jobs.harness is not known: nonsense",
            id="unknown harness",
        ),
        pytest.param(
            {"harness": "none", "wake_command": "{fake} {thread}"},
            THREAD,
            "jobs.harness is none",
            id="harness none",
        ),
        pytest.param(
            {"wake_command": "no-such-program-here {thread}"},
            THREAD,
            "was not found: no-such-program-here",
            id="program missing",
        ),
        pytest.param(
            {"wake_command": '{fake} "unclosed'}, THREAD, "cannot be read", id="bad quoting"
        ),
        pytest.param(
            {"wake_command": "{fake} {thread}"}, "", "thread is not known", id="no thread"
        ),
    ],
)
def test_a_job_that_can_wake_nobody_runs_and_says_how_to_ask(
    outside: Outside, settings: dict[str, str] | None, thread: str, why: str
) -> None:
    if settings is not None:
        outside.ok("enable")
        for key, value in settings.items():
            outside.set(key, value.replace("{fake}", str(outside.harness)))
    asked = ["--wake", "--notify", "true", *(["--thread", thread] if thread else [])]
    done = outside.run("submit", *asked, "--", "true")
    assert done.returncode == 0, done.stderr
    assert re.fullmatch(r"[0-9a-f]{32}\n", done.stdout), done.stdout
    job = done.stdout.strip()
    assert f"bcoord wait {job}" in done.stderr
    assert why in done.stderr
    shown = json.loads(outside.ok("submit", "--json", *asked, "--", "true"))
    assert shown["wake"] is False
    assert why in shown["wake_problem"]
    for each in (job, shown["id"]):
        found = outside.told(each, 1)
        assert (found["state"], found["wake"]) == ("succeeded", False)
        assert [told["way"] for told in found["notifications"]] == ["command"]
    assert outside.recorded() == []


@pytest.mark.parametrize("settings", ["preset", "old file"])
def test_t3_code_is_woken_as_before_by_the_preset_and_by_an_old_file(
    outside: Outside, settings: str
) -> None:
    log = outside.root / "t3.calls"
    outside.recorder("t3", log)
    if settings == "preset":
        outside.ok("enable")
        outside.set("harness", "t3-code")
    else:
        path = outside.root / ".config" / "bcoord" / "config.toml"
        path.parent.mkdir(parents=True)
        path.write_text(OLD_JOBS)
    job = outside.submit("--wake", "--label", "same", "--", "true", T3CODE_THREAD_ID=THREAD)
    found = outside.told(job, 1)
    assert (found["thread"], found["wake"]) == (THREAD, True)
    (argv,) = outside.recorded(log)
    assert argv[:3] == ["thread", "send", THREAD]
    assert len(argv) == 4
    assert re.fullmatch(message_of(job, "same"), argv[3]), argv[3]


def test_with_default_settings_t3_is_never_called(enabled: Outside) -> None:
    log = enabled.root / "t3.calls"
    enabled.recorder("t3", log)
    done = enabled.run(
        "submit", "--wake", "--notify", "true", "--", "true", T3CODE_THREAD_ID=THREAD
    )
    assert done.returncode == 0, done.stderr
    found = enabled.told(done.stdout.strip(), 1)
    assert (found["thread"], found["wake"]) == ("", False)
    assert enabled.recorded(log) == []


def test_a_module_in_the_working_directory_is_not_imported(enabled: Outside) -> None:
    planted = enabled.root / "planted"
    planted.mkdir()
    (planted / "selectors.py").write_text("raise RuntimeError('planted')\n")

    def run(*arguments: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, "-P", "-m", "ballastd_coord", *arguments],
            env=enabled.env,
            cwd=planted,
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )

    done = run("submit", "--", "true")
    assert done.returncode == 0, done.stderr
    waited = run("wait", done.stdout.strip(), "--timeout", "30")
    assert waited.returncode == 0, waited.stdout + waited.stderr


class Client:
    def __init__(self, outside: Outside, *options: str) -> None:
        self.process = subprocess.Popen(
            [*BCOORD, "mcp", *options],
            env=outside.env,
            cwd=outside.work,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
        )
        assert self.process.stdin is not None
        assert self.process.stdout is not None
        self.sink: IO[bytes] = self.process.stdin
        self.lines: queue.Queue[bytes] = queue.Queue()
        self.number = 0
        self.reader = threading.Thread(target=self._read, args=(self.process.stdout,))
        self.reader.start()

    def _read(self, source: IO[bytes]) -> None:
        with source:
            for line in source:
                self.lines.put(line)

    def send(self, line: bytes) -> None:
        self.sink.write(line + b"\n")
        self.sink.flush()

    def receive(self) -> dict[str, Any]:
        found = json.loads(self.lines.get(timeout=DEADLINE_S))
        assert isinstance(found, dict)
        assert found["jsonrpc"] == "2.0"
        return found

    def ask(self, method: str, params: dict[str, Any] | None = None) -> int:
        self.number += 1
        message = {"jsonrpc": "2.0", "id": self.number, "method": method, "params": params or {}}
        self.send(json.dumps(message).encode())
        return self.number

    def request(self, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        number = self.ask(method, params)
        reply = self.receive()
        assert reply["id"] == number
        return reply

    def call(self, tool: str, **arguments: Any) -> tuple[bool, dict[str, Any]]:
        reply = self.request("tools/call", {"name": tool, "arguments": arguments})
        result = reply["result"]
        assert json.loads(result["content"][0]["text"]) == result["structuredContent"]
        return result["isError"], result["structuredContent"]

    def good(self, tool: str, **arguments: Any) -> dict[str, Any]:
        failed, data = self.call(tool, **arguments)
        assert not failed, data
        return data

    def close(self) -> None:
        with suppress(OSError):
            self.sink.close()
        try:
            code = self.process.wait(timeout=DEADLINE_S)
        finally:
            self.process.kill()
            self.reader.join(DEADLINE_S)
        assert code == 0
        while not self.lines.empty():
            json.loads(self.lines.get())


@pytest.fixture
def looking(enabled: Outside) -> Iterator[Client]:
    client = Client(enabled)
    yield client
    client.close()


@pytest.fixture
def client(enabled: Outside) -> Iterator[Client]:
    made = Client(enabled, "--allow-submit")
    yield made
    made.close()


def waiting_for(gate: Path) -> list[str]:
    return ["sh", "-c", 'while [ ! -e "$0" ]; do sleep 0.05; done; echo out', str(gate)]


def test_mcp_lists_no_submit_tool_unless_it_is_allowed(looking: Client, enabled: Outside) -> None:
    asked = {"protocolVersion": "2025-06-18", "capabilities": {}}
    started = looking.request("initialize", asked)["result"]
    assert started["protocolVersion"] == "2025-06-18"
    assert started["serverInfo"]["name"] == "bcoord"
    looking.send(b'{"jsonrpc":"2.0","method":"notifications/initialized"}')
    tools = looking.request("tools/list")["result"]["tools"]
    assert {tool["name"] for tool in tools} == {
        "get_status",
        "list_jobs",
        "get_job",
        "wait_job",
        "get_output",
        "cancel_job",
    }
    params = {"name": "submit_job", "arguments": {"command": ["true"]}}
    assert looking.request("tools/call", params)["error"]["code"] == -32602
    assert json.loads(enabled.ok("jobs", "--json")) == []


def test_mcp_runs_a_job_from_start_to_end_and_wakes_the_harness(
    client: Client, enabled: Outside
) -> None:
    enabled.set("wake_command", f"{enabled.harness} {{thread}} {{id}} {{message}}")
    tools = client.request("tools/list")["result"]["tools"]
    assert "submit_job" in {tool["name"] for tool in tools}
    gate = enabled.root / "gate"
    made = client.good(
        "submit_job", command=waiting_for(gate), thread=THREAD, label="by-mcp", wake=True
    )
    job = made["id"]
    assert (made["done"], made["wake"], made["thread"]) == (False, True, THREAD)
    assert [each["id"] for each in client.good("list_jobs", thread=THREAD)["jobs"]] == [job]
    assert client.good("list_jobs", thread="another")["jobs"] == []
    assert client.good("wait_job", job_id=job, timeout_s=0.2)["done"] is False
    assert client.good("get_status")["status"]["enabled"] is True
    gate.touch()
    ended = client.good("wait_job", job_id=job, timeout_s=30)
    assert (ended["done"], ended["state"], ended["exit_code"]) == (True, "succeeded", 0)
    assert client.good("get_job", job_id=job)["done"] is True
    assert client.good("get_output", job_id=job) == {"job_id": job, "output": "out\n"}
    assert client.good("get_output", job_id=job, max_bytes=2)["output"] == "t\n"
    enabled.told(job, 1)
    (argv,) = enabled.recorded()
    assert argv[:2] == [THREAD, job]
    assert re.fullmatch(message_of(job, "by-mcp"), argv[2]), argv[2]


def test_mcp_cancels_a_job_of_its_thread_only(client: Client, enabled: Outside) -> None:
    command = waiting_for(enabled.root / "never")
    job = client.good("submit_job", command=command, thread=THREAD)["id"]
    failed, data = client.call("cancel_job", job_id=job, thread="another")
    assert failed, data
    assert "another thread" in data["error"]
    client.good("cancel_job", job_id=job, thread=THREAD)
    ended = client.good("wait_job", job_id=job, timeout_s=30)
    assert (ended["done"], ended["state"]) == (True, "cancelled")


@pytest.mark.parametrize("code", [124, 2])
def test_mcp_a_job_that_failed_with_such_a_code_is_done(client: Client, code: int) -> None:
    job = client.good("submit_job", command=["sh", "-c", f"exit {code}"])["id"]
    ended = client.good("wait_job", job_id=job, timeout_s=30)
    assert (ended["done"], ended["state"], ended["exit_code"]) == (True, "failed", code)


def test_mcp_answers_a_ping_while_a_tool_waits(client: Client, enabled: Outside) -> None:
    gate = enabled.root / "gate"
    job = client.good("submit_job", command=waiting_for(gate))["id"]
    params = {"name": "wait_job", "arguments": {"job_id": job, "timeout_s": 30}}
    waiting = client.ask("tools/call", params)
    ping = client.ask("ping")
    first = client.receive()
    assert (first["id"], first["result"]) == (ping, {})
    gate.touch()
    second = client.receive()
    assert second["id"] == waiting
    assert second["result"]["structuredContent"]["done"] is True


def test_mcp_wrong_arguments_are_errors_of_the_tool_and_start_nothing(
    client: Client, enabled: Outside
) -> None:
    wrong: list[tuple[str, dict[str, Any]]] = [
        ("submit_job", {"command": ["true"], "shell": True}),
        ("submit_job", {"command": "true"}),
        ("submit_job", {"command": ["true"], "cwd": "."}),
        ("get_job", {"job_id": "nope"}),
        ("get_job", {"job_id": "0" * 32}),
        ("cancel_job", {"job_id": "--force"}),
    ]
    for tool, arguments in wrong:
        failed, data = client.call(tool, **arguments)
        assert failed, (tool, arguments, data)
        assert data["error"]
    assert json.loads(enabled.ok("jobs", "--json")) == []


def test_mcp_protocol_errors_are_answered_and_the_server_goes_on(looking: Client) -> None:
    looking.send(b"{not json")
    broken = looking.receive()
    assert (broken["id"], broken["error"]["code"]) == (None, -32700)
    assert looking.request("no/such")["error"]["code"] == -32601
    assert looking.request("ping")["result"] == {}


def test_mcp_waits_beyond_the_limit_answer_at_once_and_never_block_a_cancel(
    client: Client, enabled: Outside
) -> None:
    command = waiting_for(enabled.root / "never")
    job = client.good("submit_job", command=command)["id"]
    params = {"name": "wait_job", "arguments": {"job_id": job, "timeout_s": 120}}
    waits = {client.ask("tools/call", params) for _ in range(17)}
    early = client.receive()
    assert early["id"] in waits
    assert early["result"]["structuredContent"]["done"] is False
    waits.remove(early["id"])
    cancel = client.ask("tools/call", {"name": "cancel_job", "arguments": {"job_id": job}})
    replies = {reply["id"]: reply["result"] for reply in (client.receive() for _ in range(17))}
    assert set(replies) == waits | {cancel}
    assert not replies[cancel]["isError"]
    assert all(replies[each]["structuredContent"]["state"] == "cancelled" for each in waits)


@pytest.mark.parametrize(
    "arguments",
    [
        pytest.param({"command": ["true"], "cwd": "/" + "x" * 300}, id="cwd too long"),
        pytest.param({"command": ["true", "x" * 4_000_000]}, id="argument too long"),
    ],
)
def test_mcp_what_the_system_refuses_is_an_error_of_the_tool(
    client: Client, enabled: Outside, arguments: dict[str, Any]
) -> None:
    failed, data = client.call("submit_job", **arguments)
    assert failed, data
    assert set(data) == {"error"}
    assert data["error"]
    assert json.loads(enabled.ok("jobs", "--json")) == []


def test_mcp_ends_quietly_when_nobody_reads_its_answers(enabled: Outside) -> None:
    with subprocess.Popen(
        [*BCOORD, "mcp"],
        env=enabled.env,
        cwd=enabled.work,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    ) as process:
        assert process.stdin is not None
        assert process.stdout is not None
        assert process.stderr is not None
        process.stdout.close()
        try:
            process.stdin.write(b'{"jsonrpc":"2.0","id":1,"method":"ping"}\n')
            process.stdin.close()
            code = process.wait(timeout=DEADLINE_S)
        finally:
            process.kill()
        assert (code, process.stderr.read()) == (0, b"")
