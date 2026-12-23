"""``[workloads.metrics]``: one bounded GET against a throwaway loopback server."""

from __future__ import annotations

import json
import socket
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager, suppress
from typing import Any

import pytest
from pydantic import ValidationError

from ballastd import metrics
from ballastd.metrics import (
    MetricsSource,
    OllamaModel,
    OllamaReading,
    VllmReading,
    read_metrics,
    tokens_since,
)

Respond = Callable[[socket.socket], None]

VLLM = """\
# HELP vllm:num_requests_running Number of requests in model execution batches.
# TYPE vllm:num_requests_running gauge
vllm:num_requests_running{engine="0",model_name="org/model-7b"} 3.0
vllm:num_requests_running{engine="1",model_name="org/model-7b"} 2.0
vllm:num_requests_waiting{engine="0",model_name="org/model-7b"} 1.0
vllm:num_requests_waiting{engine="1",model_name="org/model-7b"} 0.0
# TYPE vllm:kv_cache_usage_perc gauge
vllm:kv_cache_usage_perc{engine="0",model_name="org/model-7b"} 0.25
vllm:kv_cache_usage_perc{engine="1",model_name="org/model-7b"} 0.625
# TYPE vllm:prompt_tokens_total counter
vllm:prompt_tokens_total{engine="0",model_name="org/model-7b"} 1.5e+03
vllm:prompt_tokens_total{engine="1",model_name="org/model-7b"} 500.0
# TYPE vllm:generation_tokens_total counter
vllm:generation_tokens_total{engine="0",model_name="org/model-7b"} 4000.0 1766500000000
vllm:generation_tokens_total{engine="1",model_name="org/model-7b"} 250.0
vllm:generation_tokens_created{engine="0",model_name="org/model-7b"} 1.7665e+09
process_resident_memory_bytes 1.2e+09
"""


def reply(body: str | bytes, status: str = "200 OK", *extra: str) -> Respond:
    content = body.encode() if isinstance(body, str) else body
    head = "".join(f"{line}\r\n" for line in (f"HTTP/1.0 {status}", *extra))
    return lambda conn: conn.sendall(f"{head}\r\n".encode() + content)


@contextmanager
def serving(respond: Respond, seen: list[bytes] | None = None) -> Iterator[str]:
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen(8)
    listener.settimeout(0.05)
    done = threading.Event()

    def handle(conn: socket.socket) -> None:
        with conn, suppress(OSError):
            conn.settimeout(5)
            request = b""
            while b"\r\n\r\n" not in request:
                chunk = conn.recv(4096)
                if not chunk:
                    return
                request += chunk
            if seen is not None:
                seen.append(request)
            respond(conn)

    def accept() -> None:
        while not done.is_set():
            with suppress(TimeoutError):
                conn, _ = listener.accept()
                handle(conn)

    thread = threading.Thread(target=accept, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{listener.getsockname()[1]}"
    finally:
        done.set()
        thread.join(10)
        listener.close()


def read(kind: str, respond: Respond, timeout_s: float = 5.0) -> Any:
    with serving(respond) as url:
        source = MetricsSource.model_validate({"kind": kind, "url": url})
        return read_metrics(source, timeout_s)


@pytest.mark.parametrize(("kind", "path"), [("vllm", "/metrics"), ("ollama", "/api/ps")])
def test_one_plain_get_of_the_fixed_path_without_credentials(kind: str, path: str) -> None:
    seen: list[bytes] = []
    with serving(reply('{"models": []}'), seen) as url:
        read_metrics(MetricsSource.model_validate({"kind": kind, "url": url + "/"}), 5)
    (request,) = seen
    lines = request.decode("ascii").split("\r\n")
    assert lines[0] == f"GET {path} HTTP/1.0"
    assert f"Host: {url.removeprefix('http://')}" in lines
    assert not [line for line in lines if line.lower().startswith(("authorization", "cookie"))]


def test_engines_are_summed_and_the_fullest_cache_counts() -> None:
    assert read("vllm", reply(VLLM)) == VllmReading(
        generated_tokens=4250.0,
        prompt_tokens=2000.0,
        running=5.0,
        waiting=1.0,
        kv_cache=0.625,
    )


def test_the_old_cache_name_is_read() -> None:
    text = 'vllm:gpu_cache_usage_perc{model_name="m"} 0.5\n'
    assert read("vllm", reply(text)) == VllmReading(kv_cache=0.5)


def test_a_missing_series_is_unknown_and_a_real_zero_is_zero() -> None:
    text = 'vllm:num_requests_running{model_name="m"} 0.0\n'
    assert read("vllm", reply(text)) == VllmReading(running=0.0)
    assert read("vllm", reply("# nothing here\n")) == VllmReading()


@pytest.mark.parametrize("value", ["NaN", "+Inf", "-Inf", "-1.0"])
def test_a_value_that_is_no_amount_is_left_out(value: str) -> None:
    text = (
        f'vllm:num_requests_running{{engine="0"}} {value}\n'
        f'vllm:kv_cache_usage_perc{{engine="0"}} {value}\n'
        'vllm:num_requests_waiting{engine="0"} 2.0\n'
    )
    assert read("vllm", reply(text)) == VllmReading(waiting=2.0)


def test_a_cache_figure_above_one_is_not_a_share() -> None:
    assert read("vllm", reply("vllm:kv_cache_usage_perc 37.0\n")) == VllmReading()


def test_ollama_lists_the_loaded_models() -> None:
    body = json.dumps(
        {
            "models": [
                {
                    "name": "llama3.2:latest",
                    "model": "llama3.2:latest",
                    "size": 6_654_289_920,
                    "size_vram": 6_654_289_920,
                    "digest": "a" * 64,
                    "expires_at": "2026-12-23T12:00:00Z",
                },
                {"name": "odd", "size": True, "size_vram": -1},
                {"name": "huge", "size": 2**63, "size_vram": 1.5},
                {"name": "n" * 500, "size_vram": 0},
                {"size": 1},
                {"name": 7},
                "text",
            ]
        }
    )
    assert read("ollama", reply(body)) == OllamaReading(
        (
            OllamaModel("llama3.2:latest", 6_654_289_920, 6_654_289_920),
            OllamaModel("odd", None, None),
            OllamaModel("huge", None, None),
            OllamaModel("n" * 120, None, 0),
        )
    )


def test_ollama_with_nothing_loaded_and_with_very_many() -> None:
    assert read("ollama", reply('{"models": []}')) == OllamaReading(())
    many = json.dumps({"models": [{"name": f"m{i}"} for i in range(100)]})
    assert len(read("ollama", reply(many)).models) == 32


@pytest.mark.parametrize(
    "body",
    [
        "",
        "garbage",
        "{",
        "[]",
        "null",
        '"models"',
        "{}",
        '{"models": {}}',
        '{"models": null}',
        b"\xff\xfe",
        "[" * 200_000,
    ],
    ids=lambda body: repr(body[:12]),
)
def test_an_unusable_ollama_answer_is_nothing(body: str | bytes) -> None:
    assert read("ollama", reply(body)) is None


def test_an_unusable_vllm_answer_is_nothing() -> None:
    assert read("vllm", reply(b"\xff\xfe")) is None


@pytest.mark.parametrize("status", ["201 Created", "404 Not Found", "500 Error", "2000 OK"])
def test_only_a_200_counts(status: str) -> None:
    assert read("vllm", reply(VLLM, status)) is None


@pytest.mark.parametrize("raw", [b"", b"HTTP/1.0 200 OK\r\n", b"200 OK\r\n\r\nx", b"junk"])
def test_a_broken_reply_is_nothing(raw: bytes) -> None:
    assert read("vllm", lambda conn: conn.sendall(raw)) is None


def test_a_redirect_is_not_followed() -> None:
    followed: list[bytes] = []
    with serving(reply(VLLM), followed) as target:
        assert read("vllm", reply(VLLM, "302 Found", f"Location: {target}/metrics")) is None
    assert followed == []


@pytest.mark.parametrize("header", ["Transfer-Encoding: chunked", "transfer-encoding: CHUNKED"])
def test_a_chunked_reply_is_refused(header: str) -> None:
    assert read("vllm", reply("0\r\n\r\n", "200 OK", header)) is None


def test_an_oversized_reply_is_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    assert metrics._MAX_REPLY == 4 * 1024 * 1024
    monkeypatch.setattr(metrics, "_MAX_REPLY", 100_000)
    head = "vllm:num_requests_running 1\n"
    assert read("vllm", reply(head + "#" * 90_000)) == VllmReading(running=1.0)
    assert read("vllm", reply(head + "#" * 100_000)) is None


def test_the_real_size_limit_holds() -> None:
    assert read("vllm", reply(b"#" * (4 * 1024 * 1024 + 1))) is None


@pytest.mark.parametrize("first", [b"", b"HTTP/1.0 200 OK\r\n\r\n"])
def test_a_slow_trickle_ends_within_the_timeout(first: bytes) -> None:
    release = threading.Event()

    def trickle(conn: socket.socket) -> None:
        conn.sendall(first)
        for _ in range(200):
            if release.wait(0.05):
                return
            conn.sendall(b"x")

    with serving(trickle) as url:
        source = MetricsSource.model_validate({"kind": "vllm", "url": url})
        began = time.monotonic()
        assert read_metrics(source, 0.4) is None
        took = time.monotonic() - began
        release.set()
    assert 0.3 < took < 3


def test_a_silent_server_ends_at_the_timeout() -> None:
    release = threading.Event()
    with serving(lambda _: void(release.wait(10))) as url:
        source = MetricsSource.model_validate({"kind": "vllm", "url": url})
        began = time.monotonic()
        assert read_metrics(source, 0.3) is None
        assert time.monotonic() - began < 3
        release.set()


def void(_: object) -> None:
    return None


def test_a_closed_port_is_nothing() -> None:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        url = f"http://127.0.0.1:{sock.getsockname()[1]}"
        source = MetricsSource.model_validate({"kind": "vllm", "url": url})
        assert read_metrics(source, 1) is None


QUIET_ENGINE = """vllm:num_requests_running{engine="0"} 0.0
vllm:num_requests_waiting{engine="0"} 0.0
vllm:generation_tokens_total{engine="0"} 5.0
vllm:prompt_tokens_total{engine="0"} 5.0
"""


@pytest.mark.parametrize(
    "line",
    [
        'vllm:num_requests_running{engine="1"}  1',
        'vllm:num_requests_running{engine="1"}\t1.0 ',
        ' vllm:num_requests_running {engine="1"} 1 -5\r',
        'vllm:num_requests_running{engine="\u2028\x0b"} 1',
    ],
)
def test_a_running_request_is_seen_however_the_line_is_spaced(line: str) -> None:
    found = read("vllm", reply(QUIET_ENGINE + line + "\n"))
    assert isinstance(found, VllmReading)
    assert found.running == 1.0


@pytest.mark.parametrize("line", ["{} NaN", "{} -1", "{} 1 2 3", "{} one", "{", "", " 1e999"])
def test_a_line_that_cannot_be_read_makes_its_figure_unknown(line: str) -> None:
    found = read("vllm", reply(f"{QUIET_ENGINE}vllm:num_requests_running{line}\n"))
    assert isinstance(found, VllmReading)
    assert (found.running, found.waiting) == (None, 0.0)


def test_equal_totals_of_other_engines_are_other_counters() -> None:
    def tokens(one: int, two: int, started: int = 1) -> VllmReading:
        name = "vllm:generation_tokens_total"
        text = (
            f'{name}{{e="0"}} {one}\n{name}{{e="1"}} {two}\nprocess_start_time_seconds {started}\n'
        )
        found = read("vllm", reply(text))
        assert isinstance(found, VllmReading)
        assert found.generated_tokens == 10.0
        return found

    assert tokens(5, 5).counters == tokens(5, 5).counters
    assert tokens(5, 5).counters != tokens(0, 10).counters
    assert tokens(5, 5).counters != tokens(5, 5, started=2).counters


@pytest.mark.parametrize("filler", [" ", "{", "}", "\t", "1 "])
def test_a_long_damaged_line_costs_no_time(filler: str) -> None:
    text = f"{QUIET_ENGINE}vllm:num_requests_running{filler * 500_000}x\n"
    began = time.process_time()
    found = read("vllm", reply(text))
    assert time.process_time() - began < 1
    assert isinstance(found, VllmReading)
    assert found.running is None


def test_a_key_is_sent_only_if_one_is_configured(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MODEL_KEY", "k" * 40)
    seen: list[bytes] = []
    with serving(reply(QUIET_ENGINE), seen) as url:
        plain = MetricsSource(kind="vllm", url=url)
        keyed = MetricsSource(kind="vllm", url=url, api_key_env="MODEL_KEY")
        assert read_metrics(plain, 5) is not None
        assert read_metrics(keyed, 5) is not None
    assert [b"Authorization: Bearer " + b"k" * 40 in request for request in seen] == [False, True]
    assert "k" * 40 not in repr(keyed)


@pytest.mark.parametrize("key", [None, "", "two words", "line\r\nX-Injected: 1", "caf\u00e9"])
def test_without_a_usable_key_nothing_is_sent(
    monkeypatch: pytest.MonkeyPatch, key: str | None
) -> None:
    monkeypatch.delenv("MODEL_KEY", raising=False)
    if key is not None:
        monkeypatch.setenv("MODEL_KEY", key)
    seen: list[bytes] = []
    with serving(reply(QUIET_ENGINE), seen) as url:
        assert read_metrics(MetricsSource(kind="vllm", url=url, api_key_env="MODEL_KEY"), 5) is None
    assert seen == []


@pytest.mark.parametrize("name", ["", "A B", "1A", "BALLASTD_READ_TOKEN", "ballast_token"])
def test_the_name_of_the_key_is_checked(name: str) -> None:
    with pytest.raises(ValidationError):
        MetricsSource(kind="vllm", url="http://127.0.0.1:8000", api_key_env=name)


def test_another_counter_that_went_back_makes_the_rate_unknown() -> None:
    def reading(generated: float, prompt: float) -> VllmReading:
        names = {"generation": generated, "prompt": prompt}
        counters = frozenset((f"vllm:{n}_tokens_total", 'engine="0"', v) for n, v in names.items())
        return VllmReading(generated_tokens=generated, prompt_tokens=prompt, counters=counters)

    assert tokens_since(reading(10, 1000), reading(50, 30), "generated") is None
    assert tokens_since(reading(10, 1000), reading(50, 1030), "generated") == 40
