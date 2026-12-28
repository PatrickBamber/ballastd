"""``bcoord mcp``: the submitted jobs as MCP tools, for an agent of any harness.

It reads JSON-RPC 2.0 messages from its standard input, one on each line, and answers on its
standard output. There is no port, no state and no network. Each tool runs the real ``bcoord``
command, so it means the same, obeys the same configuration, and cannot print into the protocol.

Starting a command for an agent is more than looking at jobs: the harness may ask a person before it
runs something in a shell, and an MCP tool can get around that. So ``submit_job`` is there only with
``--allow-submit``. It takes a list of arguments, never a command line.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import threading
from collections.abc import Callable, Mapping
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import IO, Any, Final

from ballastd_coord import __version__
from ballastd_coord.config import CLASSES
from ballastd_coord.critical import MOST_IDS, TIERS
from ballastd_coord.jobs import FINISHED

__all__ = ["PROTOCOL_VERSIONS", "Server", "serve"]

PROTOCOL_VERSIONS: Final = ("2025-11-25", "2025-06-18", "2024-11-05")
"""Not 2025-03-26: only that one has batches."""
_PARSE_ERROR: Final = -32700
_INVALID_REQUEST: Final = -32600
_NO_METHOD: Final = -32601
_INVALID_PARAMS: Final = -32602
_INTERNAL_ERROR: Final = -32603
_LONGEST_WAIT_S: Final = 300
_MOST_BYTES: Final = 2**20
_WAITS: Final = 16
"""How many calls of ``wait_job`` may really wait. More are answered at once: not done yet."""
_OTHERS: Final = 8
_ANSWERS_WITHIN_S: Final = 90.0

Json = dict[str, Any]


class _Wrong(Exception):
    """The arguments of a tool, or what ``bcoord`` said about them."""


class _Protocol(Exception):
    def __init__(self, code: int, text: str) -> None:
        super().__init__(text)
        self.code = code


def _bcoord(*arguments: str, cwd: str | None = None, extra_s: float = 0) -> bytes:
    """What the command prints. It fails if it prints nothing and says why: the exit code alone does
    not tell, as ``bcoord wait`` ends with that of the job."""
    try:
        done = subprocess.run(
            [sys.executable, "-P", "-m", "ballastd_coord", *arguments],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            cwd=cwd,
            timeout=_ANSWERS_WITHIN_S + extra_s,
            check=False,
        )
    except subprocess.TimeoutExpired:
        raise _Wrong("bcoord did not answer in time") from None
    if done.returncode and not done.stdout:
        text = done.stderr.decode(errors="replace").strip()
        raise _Wrong(text[-2000:] or f"bcoord ended with exit code {done.returncode}")
    return done.stdout


def _record(text: bytes) -> Json:
    found = json.loads(text)
    if not isinstance(found, dict):
        raise _Wrong("bcoord answered something else than a job")
    return {**found, "done": found["state"] in FINISHED}


def _status(_: Json) -> Json:
    found = json.loads(_bcoord("status", "--json"))
    return {"status": found}


def _list(given: Json) -> Json:
    whose = [f"--thread={given['thread']}"] if "thread" in given else []
    return {"jobs": json.loads(_bcoord("jobs", "--json", *whose))}


def _get(given: Json) -> Json:
    return _record(_bcoord("status", given["job_id"], "--json"))


def _wait(given: Json) -> Json:
    longest = given.get("timeout_s", 60)
    asked = ("wait", given["job_id"], f"--timeout={longest}", "--json")
    return _record(_bcoord(*asked, extra_s=longest))


def _output(given: Json) -> Json:
    size = given.get("max_bytes", 16384)
    data = _bcoord("output", given["job_id"], f"--bytes={size}")
    return {"job_id": given["job_id"], "output": data.decode(errors="replace")}


def _cancel(given: Json) -> Json:
    whose = [f"--thread={given['thread']}"] if "thread" in given else []
    _bcoord("cancel", given["job_id"], *whose)
    return _get(given)


def _submit(given: Json) -> Json:
    cwd = given.get("cwd")
    if cwd is not None and not (Path(cwd).is_absolute() and Path(cwd).is_dir()):
        raise _Wrong("cwd has to be the absolute path of a directory")
    names = {
        "class": "--class",
        "memory": "--mem",
        "label": "--label",
        "key": "--key",
        "thread": "--thread",
        "run_id": "--run-id",
        "max_wait_s": "--max-wait",
        "tier": "--tier",
    }
    options = [f"{flag}={given[name]}" for name, flag in names.items() if name in given]
    for name, flag in (("depends_on", "--depends-on"), ("blocks", "--blocks")):
        if given.get(name):
            options.append(f"{flag}={','.join(given[name])}")
    if given.get("allow_failed_dependencies"):
        options.append("--allow-failed-dependencies")
    if "wake" in given:
        options.append("--wake" if given["wake"] else "--no-wake")
    return _record(_bcoord("submit", "--json", *options, "--", *given["command"], cwd=cwd))


def _is_text(value: object) -> bool:
    """Whether it can be an argument of a program: no NUL and no half of a character."""
    return isinstance(value, str) and "\0" not in value and _encodes(value)


def _encodes(value: str) -> bool:
    try:
        value.encode()
    except UnicodeEncodeError:
        return False
    return True


@dataclass(frozen=True, slots=True)
class Field:
    """One argument. The schema that an agent sees and the check come from the same place."""

    kind: str
    about: str
    needed: bool = False
    pattern: str = ""
    choices: tuple[str, ...] = ()
    low: float = 0
    high: float = 0
    most: int = 0
    """Of a list: how many it may hold. 0: it needs at least one and has no limit."""

    def schema(self) -> Json:
        found: Json = {"type": self.kind, "description": self.about}
        if self.kind == "array":
            item = {"type": "string"} | ({"pattern": f"^{self.pattern}$"} if self.pattern else {})
            found |= {"items": item, **({"maxItems": self.most} if self.most else {"minItems": 1})}
        elif self.pattern:
            found["pattern"] = f"^{self.pattern}$"
        if self.choices:
            found["enum"] = list(self.choices)
        if self.high:
            found |= {"minimum": self.low, "maximum": self.high}
        return found

    def problem(self, value: object) -> str:
        """What is wrong with the value, or nothing."""
        if self.kind == "array":
            return self._wrong_list(value)
        if self.kind == "boolean":
            return "" if isinstance(value, bool) else "has to be true or false"
        if self.kind == "string":
            return self._wrong_text(value)
        kinds = int if self.kind == "integer" else (int, float)
        if isinstance(value, bool) or not isinstance(value, kinds):
            return f"has to be a number ({self.kind})"
        fits = self.low <= value <= self.high
        return "" if fits else f"has to be from {self.low:g} to {self.high:g}"

    def _wrong_list(self, value: object) -> str:
        if not isinstance(value, list) or not all(map(_is_text, value)):
            return "has to be a list of text"
        if self.most and len(value) > self.most:
            return f"may have at most {self.most} entries"
        if not self.most and not value:
            return "has to be a list of text"
        if self.pattern and any(re.fullmatch(self.pattern, each) is None for each in value):
            return "has an entry of the wrong form"
        return ""

    def _wrong_text(self, value: object) -> str:
        if not isinstance(value, str) or not _is_text(value):
            return "has to be text"
        if self.pattern and re.fullmatch(self.pattern, value) is None:
            return "has the wrong form"
        wrong = self.choices and value not in self.choices
        return f"has to be one of {', '.join(self.choices)}" if wrong else ""


@dataclass(frozen=True, slots=True)
class Tool:
    name: str
    about: str
    run: Callable[[Json], Json]
    fields: Mapping[str, Field]
    changes: bool = False
    destroys: bool = False

    def describe(self) -> Json:
        return {
            "name": self.name,
            "description": self.about,
            "inputSchema": {
                "type": "object",
                "properties": {name: field.schema() for name, field in self.fields.items()},
                "required": [name for name, field in self.fields.items() if field.needed],
                "additionalProperties": False,
            },
            "annotations": {
                "readOnlyHint": not self.changes,
                "destructiveHint": self.destroys,
                "openWorldHint": False,
            },
        }

    def check(self, given: Json) -> None:
        if unknown := sorted(set(given) - set(self.fields)):
            raise _Wrong(f"unknown arguments: {', '.join(unknown)[:200]}")
        for name, field in self.fields.items():
            if name not in given:
                if field.needed:
                    raise _Wrong(f"{name} is missing")
            elif problem := field.problem(given[name]):
                raise _Wrong(f"{name} {problem}")


_JOB: Final = Field("string", "The ID of the job.", needed=True, pattern="[0-9a-f]{32}")
_CLAIM: Final = r"[A-Za-z0-9][\x21-\x7e]{0,511}"
_EITHER_ID: Final = r"(?:[0-9a-f]{12}|[0-9a-f]{32})"
_THREAD: Final = Field("string", "The ID of your thread, if you have one.", pattern=_CLAIM)

_TOOLS: Final = (
    Tool(
        "get_status",
        "What runs and waits on this computer, and why. `schedule` has the order, what waits for "
        "another job, and the critical path.",
        _status,
        {},
    ),
    Tool("list_jobs", "The submitted jobs, newest first.", _list, {"thread": _THREAD}),
    Tool("get_job", "One job: its state, exit code and times.", _get, {"job_id": _JOB}),
    Tool(
        "wait_job",
        "Wait until a job ended, or until `timeout_s` passed. `done: false` means that it goes on: "
        "call this again.",
        _wait,
        {
            "job_id": _JOB,
            "timeout_s": Field("number", "Default: 60 seconds.", high=_LONGEST_WAIT_S),
        },
    ),
    Tool(
        "get_output",
        "The last part of what a job printed.",
        _output,
        {
            "job_id": _JOB,
            "max_bytes": Field("integer", "Default: 16384.", low=1, high=_MOST_BYTES),
        },
    ),
    Tool(
        "cancel_job",
        "Ask a job to end; it is forced later if it does not. A job of another thread is refused.",
        _cancel,
        {"job_id": _JOB, "thread": _THREAD},
        changes=True,
        destroys=True,
    ),
)
_SUBMIT: Final = Tool(
    "submit_job",
    "Start a command that outlives this turn, and return its `id` at once. No shell reads it. If "
    "`wake` in the answer is true, your thread gets a message when the job ends. If it is false, "
    "nobody tells you: call wait_job.",
    _submit,
    {
        "command": Field("array", "The program and its arguments.", needed=True),
        "cwd": Field("string", "Absolute path. Default: where this server was started."),
        "class": Field("string", "Default: batch, which gives way to others.", choices=CLASSES),
        "memory": Field("string", "Wait until this fits, for example 8G."),
        "label": Field("string", "Shown instead of the program's name. No secrets."),
        "key": Field("string", "The same key again returns the same job and starts nothing."),
        "thread": _THREAD,
        "run_id": Field("string", "The run of that thread.", pattern=_CLAIM),
        "max_wait_s": Field("number", "Give up if it has not begun after this.", high=31_536_000),
        "tier": Field(
            "string",
            "How important it is while jobs wait. Default: queue.default_tier.",
            choices=tuple(TIERS),
        ),
        "depends_on": Field(
            "array",
            "IDs of jobs that have to succeed before this one begins.",
            pattern=_EITHER_ID,
            most=MOST_IDS,
        ),
        "blocks": Field(
            "array",
            "IDs of jobs that have not begun and shall wait until this one succeeded.",
            pattern=_EITHER_ID,
            most=MOST_IDS,
        ),
        "allow_failed_dependencies": Field(
            "boolean", "Begin also if a job in `depends_on` failed. Default: false."
        ),
        "wake": Field("boolean", "Whether your thread is told. Default: jobs.wake."),
    },
    changes=True,
    destroys=True,
)


def _result(data: Json, *, is_error: bool = False) -> Json:
    text = json.dumps(data, sort_keys=True)
    content = [{"type": "text", "text": text}]
    return {"content": content, "structuredContent": data, "isError": is_error}


def _error(number: object, code: int, text: str) -> Json:
    return {"jsonrpc": "2.0", "id": number, "error": {"code": code, "message": text}}


class Server:
    def __init__(self, *, allow_submit: bool = False) -> None:
        tools = (*_TOOLS, _SUBMIT) if allow_submit else _TOOLS
        self._tools = {tool.name: tool for tool in tools}
        self._waits = threading.BoundedSemaphore(_WAITS)

    def handle(self, message: object) -> Json | None:
        """The answer to one message, or ``None`` if it wants none."""
        fields = message if isinstance(message, dict) else {}
        method, number = fields.get("method"), fields.get("id")
        known = isinstance(number, str | int) and not isinstance(number, bool)
        whole = fields.get("jsonrpc") == "2.0" and (known or "id" not in fields)
        if whole and (
            "id" not in fields or ("method" not in fields and {"result", "error"} & set(fields))
        ):
            return None
        if not whole or not isinstance(method, str):
            return _error(number if known else None, _INVALID_REQUEST, "Invalid Request")
        params = fields.get("params")
        params = {} if params is None else params
        try:
            if not isinstance(params, dict):
                raise _Protocol(_INVALID_PARAMS, "params has to be an object")
            return {"jsonrpc": "2.0", "id": number, "result": self._answer(method, params)}
        except _Protocol as exc:
            return _error(number, exc.code, str(exc))
        except Exception as exc:
            return _error(number, _INTERNAL_ERROR, f"Internal error ({type(exc).__name__})")

    def _answer(self, method: str, params: Json) -> Json:
        if method == "initialize":
            asked = params.get("protocolVersion")
            return {
                "protocolVersion": asked if asked in PROTOCOL_VERSIONS else PROTOCOL_VERSIONS[0],
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": {"name": "bcoord", "version": __version__},
                "instructions": "Jobs that outlive your turn. Keep the ID of a job. Unless its "
                "`wake` is true, nobody tells you when it ends: call wait_job.",
            }
        if method == "ping":
            return {}
        if method == "tools/list":
            return {"tools": [tool.describe() for tool in self._tools.values()]}
        if method == "tools/call":
            return self._call(params)
        raise _Protocol(_NO_METHOD, "Method not found")

    def _call(self, params: Json) -> Json:
        name, given = params.get("name"), params.get("arguments")
        given = {} if given is None else given
        if not isinstance(name, str) or not isinstance(given, dict):
            raise _Protocol(_INVALID_PARAMS, "expected {name: string, arguments?: object}")
        if (tool := self._tools.get(name)) is None:
            raise _Protocol(_INVALID_PARAMS, f"Unknown tool: {name[:100]}")
        try:
            tool.check(given)
            return _result(self._run(tool, given))
        except _Wrong as exc:
            return _result({"error": str(exc)}, is_error=True)
        except OSError as exc:
            why = f"bcoord cannot be started that way: {exc.strerror or type(exc).__name__}"
            return _result({"error": why}, is_error=True)

    def _run(self, tool: Tool, given: Json) -> Json:
        if tool.name != "wait_job":
            return tool.run(given)
        free = self._waits.acquire(blocking=False)
        try:
            return tool.run(given if free else {**given, "timeout_s": 0})
        finally:
            if free:
                self._waits.release()


def serve(
    *, allow_submit: bool, reader: IO[bytes] | None = None, writer: IO[bytes] | None = None
) -> int:
    """Until the input ends, or nobody reads the answers. Calls that wait never take the place of
    the others, and a call that did not begin yet can be cancelled."""
    source, sink = reader or sys.stdin.buffer, writer or sys.stdout.buffer
    server, turn, unread = Server(allow_submit=allow_submit), threading.Lock(), threading.Event()
    calls: dict[object, Future[None]] = {}

    def say(reply: Json | None) -> None:
        if reply is None or unread.is_set():
            return
        with turn:
            try:
                sink.write(json.dumps(reply, separators=(",", ":")).encode() + b"\n")
                sink.flush()
            except BrokenPipeError:
                unread.set()

    def respond(line: bytes) -> None:
        try:
            message = json.loads(line)
        except (ValueError, RecursionError):
            say(_error(None, _PARSE_ERROR, "Parse error"))
            return
        method = message.get("method") if isinstance(message, dict) else None
        if method == "tools/call":
            for number in [number for number, call in calls.items() if call.done()]:
                del calls[number]
            call = pool.submit(lambda: say(server.handle(message)))
            if isinstance(message.get("id"), str | int):
                calls[message["id"]] = call
            return
        params = message.get("params") if method == "notifications/cancelled" else None
        number = params.get("requestId") if isinstance(params, dict) else None
        if isinstance(number, str | int) and (waiting := calls.get(number)) is not None:
            waiting.cancel()
        say(server.handle(message))

    with ThreadPoolExecutor(_WAITS + _OTHERS) as pool:
        for line in source:
            if unread.is_set():
                break
            if line.strip():
                respond(line)
    if unread.is_set() and writer is None:
        nowhere = os.open(os.devnull, os.O_WRONLY)
        os.dup2(nowhere, sys.stdout.fileno())
        os.close(nowhere)
    return 0
