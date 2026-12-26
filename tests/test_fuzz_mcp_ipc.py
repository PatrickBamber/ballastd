"""Property and fuzz tests for MCP framing (dispatcher, stdio, HTTP) and the HTTP client."""

from __future__ import annotations

import asyncio
import io
import json
import os
import socket
import threading
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from typing import Any

import pytest
from fastapi.testclient import TestClient
from hypothesis import HealthCheck, example, given, settings
from hypothesis import strategies as st

from ballastd.api.auth import AuthConfig, Scope
from ballastd.client import ApiError, BallastClient, DaemonUnreachable
from ballastd.mcp.server import FORBIDDEN, INTERNAL_ERROR, TOOLS, McpServer
from ballastd.mcp.transports import create_mcp_app, run_stdio

PURE = settings(
    max_examples=int(os.environ.get("BALLASTD_FUZZ_EXAMPLES", "100")),
    deadline=None,
    suppress_health_check=[HealthCheck.too_slow],
)
WIRE = settings(
    max_examples=int(os.environ.get("BALLASTD_FUZZ_EXAMPLES", "50")),
    deadline=None,
    suppress_health_check=[HealthCheck.too_slow],
)

READ_KEY = "-".join(["fuzz", "read", "0123456789"])
MUTATE_KEY = "-".join(["fuzz", "mutate", "0123456789"])
DEEP = "[" * 100_000 + "]" * 100_000
PING = {"jsonrpc": "2.0", "id": "probe-ping", "method": "ping"}
PONG = {"jsonrpc": "2.0", "id": "probe-ping", "result": {}}
JSON_HEADERS = {"content-type": "application/json"}


class Backend:
    """Accepts every backend call and records its name."""

    def __init__(self, failure: str | None = None) -> None:
        self.calls: list[str] = []
        self.failure = failure

    def __getattr__(self, name: str) -> Any:
        async def call(*_: object) -> dict[str, Any]:
            self.calls.append(name)
            if self.failure is not None:
                raise RuntimeError(self.failure)
            return {"ok": name}

        return call


scalars = (
    st.none()
    | st.booleans()
    | st.integers()
    | st.floats()
    | st.text(st.characters(exclude_categories=["Cs"]), max_size=20)
)
json_values = st.recursive(
    scalars,
    lambda child: (
        st.lists(child, max_size=4)
        | st.dictionaries(st.text(st.characters(exclude_categories=["Cs"]), max_size=8), child)
    ),
    max_leaves=12,
)
ARGUMENT_NAMES = sorted({name for tool in TOOLS for name in tool.arguments.model_fields})
arguments = st.dictionaries(
    st.sampled_from(ARGUMENT_NAMES) | st.text(st.characters(codec="ascii"), max_size=6),
    json_values | st.sampled_from(["w", "12GiB", "never", 1, True]),
    max_size=5,
)
tool_names = st.sampled_from([tool.name for tool in TOOLS])
call_params = st.fixed_dictionaries(
    {},
    optional={
        "name": tool_names | json_values,
        "arguments": arguments | json_values,
        "_meta": json_values,
        "extra": json_values,
    },
)
methods = st.sampled_from(
    ["initialize", "ping", "tools/list", "tools/call", "notifications/initialized", "nope"]
)
messages = st.fixed_dictionaries(
    {},
    optional={
        "jsonrpc": st.sampled_from(["2.0", "1.0", 2.0, None]),
        "id": st.integers() | st.text(st.characters(codec="ascii"), max_size=8) | json_values,
        "method": methods | json_values,
        "params": call_params
        | st.fixed_dictionaries({"protocolVersion": json_values})
        | json_values,
        "result": json_values,
        "error": json_values,
        "extra": json_values,
    },
)
calls = st.builds(
    lambda name, args: {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {"name": name, "arguments": args},
    },
    tool_names,
    arguments,
)
anything = json_values | messages | calls | st.lists(messages | calls, max_size=5)


def check_reply(reply: object) -> None:
    """Assert that a dispatcher result is a well-formed JSON-RPC answer."""
    if reply is None:
        return
    replies = reply if isinstance(reply, list) else [reply]
    assert replies
    for item in replies:
        assert isinstance(item, dict)
        assert item["jsonrpc"] == "2.0"
        assert set(item) in ({"jsonrpc", "id", "result"}, {"jsonrpc", "id", "error"})
        assert item["id"] is None or type(item["id"]) in (int, str)
        if "error" in item:
            assert isinstance(item["error"]["code"], int)
            assert item["error"]["code"] != INTERNAL_ERROR
            assert isinstance(item["error"]["message"], str)
    json.dumps(reply)


@PURE
@given(
    message=anything,
    scopes=st.sampled_from([None, frozenset[Scope](), frozenset({Scope.READ})]),
)
def test_handle_answers_any_json(message: object, scopes: frozenset[Scope] | None) -> None:
    check_reply(asyncio.run(McpServer(Backend()).handle(message, scopes=scopes)))


@pytest.mark.parametrize("bad_id", [True, False, 1.5, [], {}, None])
def test_handle_refuses_invalid_id_types(bad_id: object) -> None:
    message = {"jsonrpc": "2.0", "id": bad_id, "method": "ping"}
    reply = asyncio.run(McpServer(Backend()).handle(message))
    assert isinstance(reply, dict)
    assert reply["id"] is None
    assert reply["error"]["code"] == -32600


@PURE
@given(args=arguments, tool=st.sampled_from([t for t in TOOLS if t.scope is Scope.MUTATE]))
def test_handle_enforces_scope_before_arguments(args: dict[str, Any], tool: Any) -> None:
    backend = Backend()
    message = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {"name": tool.name, "arguments": args},
    }
    reply = asyncio.run(McpServer(backend).handle(message, scopes=frozenset({Scope.READ})))
    assert isinstance(reply, dict)
    assert reply["error"]["code"] == FORBIDDEN
    assert backend.calls == []


def test_handle_hides_backend_failures() -> None:
    server = McpServer(Backend(failure="sentinel-secret-value"))
    message = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "doctor"}}
    reply = asyncio.run(server.handle(message))
    text = json.dumps(reply)
    assert str(INTERNAL_ERROR) in text
    assert "sentinel" not in text
    assert "Traceback" not in text


def serve(stdin: io.StringIO | io.TextIOWrapper) -> list[Any]:
    """Run the stdio transport over ``stdin`` and return the parsed replies."""
    stdout = io.StringIO()
    asyncio.run(run_stdio(McpServer(Backend()), stdin, stdout))
    return [json.loads(line) for line in stdout.getvalue().splitlines()]


frames = st.one_of(
    st.text(st.characters(exclude_characters="\n\r", exclude_categories=["Cs"]), max_size=200),
    anything.map(json.dumps),
    calls.map(json.dumps).flatmap(
        lambda text: st.integers(0, len(text) - 1).map(lambda end: text[:end])
    ),
    st.sampled_from(["", "   ", "\t", "\x00", '{"a":"\x00"}', "[" * 1500 + "]" * 1500]),
)


@WIRE
@given(lines=st.lists(frames, max_size=6))
@example(lines=["[" * 1500 + "]" * 1500])
@example(lines=["x" * 1_000_000, '"' + "y" * 1_000_000 + '"'])
def test_stdio_survives_bad_frames(lines: list[str]) -> None:
    text = "".join(f"{line}\n" for line in [*lines, json.dumps(PING)])
    replies = serve(io.StringIO(text))
    assert PONG in replies
    assert "Traceback" not in json.dumps(replies)


def test_stdio_answers_a_truncated_last_frame() -> None:
    replies = serve(io.StringIO(json.dumps(PING) + '\n{"jsonrpc":"2.0","id":2,'))
    assert PONG in replies
    assert any(r.get("error", {}).get("code") == -32700 for r in replies)


def test_stdio_survives_very_deep_json() -> None:
    assert PONG in serve(io.StringIO(f"{DEEP}\n{json.dumps(PING)}\n"))


def test_stdio_replies_to_very_deep_json() -> None:
    replies = serve(io.StringIO(f"{DEEP}\n{json.dumps(PING)}\n"))
    assert len(replies) == 2


def test_stdio_preserves_buffered_text_after_prior_read() -> None:
    raw = (json.dumps(PING).encode() + b"\n") * 2
    wrapper = io.TextIOWrapper(io.BytesIO(raw), encoding="utf-8")
    assert wrapper.readline()
    assert PONG in serve(wrapper)


def test_stdio_survives_non_utf8_bytes() -> None:
    raw = b"\xff\n" + json.dumps(PING).encode() + b"\n"
    replies = serve(io.TextIOWrapper(io.BytesIO(raw), encoding="utf-8"))
    assert PONG in replies
    assert any(r.get("error", {}).get("code") == -32700 for r in replies)


def test_stdio_ends_after_an_incomplete_utf8_sequence() -> None:
    raw = json.dumps(PING).encode() + b"\n\xe2"
    replies = serve(io.TextIOWrapper(io.BytesIO(raw), encoding="utf-8"))
    assert PONG in replies
    assert len(replies) == 2


@contextmanager
def http_app(auth: AuthConfig) -> Iterator[TestClient]:
    app = create_mcp_app(McpServer(Backend()), auth)
    with TestClient(app, base_url="http://127.0.0.1", raise_server_exceptions=False) as client:
        yield client


@pytest.fixture(scope="module")
def guarded() -> Iterator[TestClient]:
    with http_app(AuthConfig.from_tokens(read=[READ_KEY], mutate=[MUTATE_KEY])) as client:
        yield client


def check_healthy(client: TestClient, headers: dict[str, str]) -> None:
    ping = client.post("/mcp", json=PING, headers=headers)
    assert ping.status_code == 200
    assert ping.json() == PONG
    listing = client.post(
        "/mcp", json={"jsonrpc": "2.0", "id": 2, "method": "tools/list"}, headers=headers
    )
    assert listing.status_code == 200
    assert len(listing.json()["result"]["tools"]) == len(TOOLS)


def check_clean(status: int, text: str) -> None:
    assert status < 500
    assert "Traceback" not in text
    assert READ_KEY not in text
    assert MUTATE_KEY not in text


bodies = st.one_of(
    st.binary(max_size=300),
    anything.map(lambda value: json.dumps(value).encode()),
    calls.map(lambda value: json.dumps(value).encode()).flatmap(
        lambda raw: st.integers(0, len(raw) - 1).map(lambda end: raw[:end])
    ),
    st.sampled_from([b"", b"\xff\xfe\x00", b"\x00", b"[" * 200 + b"]" * 200]),
)


@WIRE
@given(
    body=bodies,
    content_type=st.sampled_from(
        ["application/json", "application/json; charset=utf-8", "text/plain", "", "x/y"]
    ),
    version=st.sampled_from([None, "2025-11-25", "1999-01-01", ""]),
)
@example(body=b'"' + b"y" * 2_000_000 + b'"', content_type="application/json", version=None)
def test_http_survives_bad_requests(
    guarded: TestClient, body: bytes, content_type: str, version: str | None
) -> None:
    headers = {"authorization": f"Bearer {MUTATE_KEY}", "content-type": content_type}
    if version is not None:
        headers["mcp-protocol-version"] = version
    response = guarded.post("/mcp", content=body, headers=headers)
    check_clean(response.status_code, response.text)
    check_healthy(guarded, {"authorization": f"Bearer {MUTATE_KEY}"})


@WIRE
@given(
    method=st.sampled_from(["GET", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS", "POST"]),
    authorization=st.none()
    | st.sampled_from(["", "Bearer", "Bearer ", "Basic abc", "Bearer wrong-token-000000000"])
    | st.text(st.characters(min_codepoint=32, max_codepoint=126), max_size=40),
)
def test_http_refuses_bad_auth(guarded: TestClient, method: str, authorization: str | None) -> None:
    headers = dict(JSON_HEADERS)
    if authorization is not None:
        headers["authorization"] = authorization
    response = guarded.request(method, "/mcp", content=b"{}", headers=headers)
    check_clean(response.status_code, response.text)
    assert response.status_code == 401
    check_healthy(guarded, {"authorization": f"Bearer {READ_KEY}"})


@pytest.mark.parametrize("method", ["GET", "DELETE", "PUT", "PATCH"])
def test_http_refuses_wrong_methods(method: str) -> None:
    with http_app(AuthConfig()) as client:
        response = client.request(method, "/mcp")
        check_clean(response.status_code, response.text)
        assert response.status_code == 405
        check_healthy(client, {})


@pytest.mark.parametrize(
    "body",
    [
        pytest.param(DEEP.encode(), id="deep"),
        pytest.param(rb'{"jsonrpc":"2.0","id":"\ud800","method":"ping"}', id="surrogate-id"),
        pytest.param(rb'{"jsonrpc":"2.0","id":1,"method":"\ud800"}', id="surrogate-method"),
        pytest.param(
            rb'{"jsonrpc":"2.0","id":1,"method":"tools/call","params":{"name":"\ud800"}}',
            id="surrogate-tool",
        ),
        pytest.param(
            rb'{"jsonrpc":"2.0","id":1,"method":"tools/call",'
            rb'"params":{"name":"doctor","arguments":{"\ud800":1}}}',
            id="surrogate-argument",
        ),
    ],
)
def test_http_does_not_fail_internally(body: bytes) -> None:
    with http_app(AuthConfig()) as client:
        response = client.post("/mcp", content=body, headers=JSON_HEADERS)
        check_clean(response.status_code, response.text)


@pytest.mark.parametrize(
    "body",
    [DEEP.encode(), rb'{"jsonrpc":"2.0","id":"\ud800","method":"ping"}'],
    ids=["deep", "surrogate"],
)
def test_http_survives_internal_failures(body: bytes) -> None:
    with http_app(AuthConfig()) as client:
        response = client.post("/mcp", content=body, headers=JSON_HEADERS)
        assert "Traceback" not in response.text
        check_healthy(client, {})


class Stub:
    """A loopback server that sends the bytes of ``reply`` to each request."""

    def __init__(self) -> None:
        self.reply = b""
        self._stop = threading.Event()
        self._socket = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._socket.bind(("127.0.0.1", 0))
        self._socket.listen()
        self._socket.settimeout(0.05)
        self.url = f"http://127.0.0.1:{self._socket.getsockname()[1]}"
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()

    def _serve(self) -> None:
        while not self._stop.is_set():
            try:
                connection, _ = self._socket.accept()
            except TimeoutError:
                continue
            with connection:
                try:
                    connection.settimeout(2)
                    request = b""
                    while b"\r\n\r\n" not in request:
                        chunk = connection.recv(65536)
                        if not chunk:
                            break
                        request += chunk
                    connection.sendall(self.reply)
                    connection.shutdown(socket.SHUT_WR)
                except OSError:
                    continue

    def close(self) -> None:
        self._stop.set()
        self._thread.join(timeout=5)
        self._socket.close()


@contextmanager
def running_stub() -> Iterator[Stub]:
    stub = Stub()
    try:
        yield stub
    finally:
        stub.close()


def response_bytes(status: int, body: bytes, length: int | None = None) -> bytes:
    size = len(body) if length is None else length
    head = f"HTTP/1.1 {status} X\r\nContent-Length: {size}\r\nConnection: close\r\n\r\n"
    return head.encode() + body


GOOD = response_bytes(200, b'{"ok": true}')


@pytest.fixture(scope="module")
def shared_stub() -> Iterator[Stub]:
    with running_stub() as stub:
        yield stub


def call_stub(stub: Stub, reply: bytes) -> None:
    """One hostile reply must give a controlled result, then a good one must work."""
    client = BallastClient(stub.url, timeout=5)
    stub.reply = reply
    with suppress(ValueError, DaemonUnreachable, ApiError):
        client.call("GET", "/status")
    stub.reply = GOOD
    assert client.call("GET", "/status") == {"ok": True}


response_bodies = st.one_of(
    st.binary(max_size=300),
    json_values.map(lambda value: json.dumps(value).encode()),
    st.fixed_dictionaries({"error": json_values}).map(lambda value: json.dumps(value).encode()),
    st.sampled_from([b"\xff\xfe", b"[" * 500 + b"]" * 500, b'{"error":{"code":']),
)
replies = st.one_of(
    st.binary(max_size=300),
    st.builds(
        response_bytes,
        st.integers(200, 599),
        response_bodies,
        st.none() | st.integers(0, 1000),
    ),
)


@WIRE
@given(reply=replies)
@example(reply=b"")
@example(reply=b"garbage\r\n\r\n")
@example(reply=b"HTTP/1.1 abc\r\n\r\n")
@example(reply=response_bytes(200, b"{", 500))
@example(reply=response_bytes(500, b'"' + b"y" * 1_000_000 + b'"'))
def test_client_controls_bad_responses(shared_stub: Stub, reply: bytes) -> None:
    call_stub(shared_stub, reply)


def test_client_controls_very_deep_response() -> None:
    with running_stub() as stub:
        call_stub(stub, response_bytes(200, DEEP.encode()))


@WIRE
@given(
    url=st.text(max_size=40)
    | st.builds(
        "{}://{}:{}".format,
        st.sampled_from(["http", "https", "ftp", ""]),
        st.text(max_size=12),
        st.integers(-5, 70000) | st.text(max_size=4),
    ),
    token=st.none() | st.text(max_size=20) | st.sampled_from(["a\r\nb", "a\x00", "\u2603"]),
    timeout=st.floats() | st.integers(-10, 10) | st.booleans(),
    uds=st.none() | st.text(max_size=10),
)
@example(url="http://127.0.0.1:1", token="", timeout=1.0, uds=None)
def test_client_constructor_controls_arguments(
    url: str, token: str | None, timeout: float, uds: str | None
) -> None:
    client: BallastClient | None = None
    message = ""
    try:
        client = BallastClient(url, uds=uds, token=token, timeout=timeout)
    except ValueError as error:
        message = str(error)
    if client is None:
        assert message
        if token is not None and len(token) >= 12 and not token.isalpha():
            assert token not in message or token in url
        return
    assert client.timeout > 0
    if token is not None:
        assert token.isprintable()
        token.encode("latin-1")


@pytest.mark.parametrize(
    "url", ["http://a b", "http://a\tb", "http://a\nb", "http://a\x00b", "http://a\x7f"]
)
def test_client_controls_bad_host(url: str) -> None:
    with pytest.raises((ValueError, DaemonUnreachable)):
        BallastClient(url, timeout=0.5).request("GET", "/status")


@pytest.mark.parametrize("timeout", [10**400, 1e300], ids=["huge-int", "huge-float"])
def test_client_controls_huge_timeout(timeout: float) -> None:
    with running_stub() as stub:
        stub.reply = GOOD
        with suppress(ValueError):
            BallastClient(stub.url, timeout=timeout).request("GET", "/status")


@pytest.mark.parametrize(
    ("url", "host", "port"),
    [
        ("http://[::1]", "::1", 80),
        ("http://[::1]:7777", "::1", 7777),
        ("https://[::1]", "::1", 443),
        ("http://localhost", "localhost", 80),
    ],
)
def test_client_keeps_an_ipv6_host_without_a_port(url: str, host: str, port: int) -> None:
    connection = BallastClient(url)._connection(1.0)
    assert (connection.host, connection.port) == (host, port)
