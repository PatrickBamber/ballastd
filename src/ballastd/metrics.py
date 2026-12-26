"""What a model server says about itself (``[workloads.metrics]``), for the web GUI.

Optional and configured per workload, like a readiness probe: the address is an
``http://`` URL on a loopback host, fetched with ``GET`` without redirects or proxies, and
without credentials unless ``api_key_env`` names the environment variable with a key. No
admission decision uses the answer. A figure that the server does not report is ``None``,
never an estimate. Each kind of server is one entry of ``_PROVIDERS``::

    [workloads.metrics]
    kind = "vllm"                       # or "ollama"
    url = "http://127.0.0.1:8000"       # base address, without /metrics
    api_key_env = "VLLM_API_KEY"        # only if the server asks for a key
"""

from __future__ import annotations

import json
import math
import os
import re
import socket
import time
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Final, Literal
from urllib.parse import urlsplit

from pydantic import StrictStr, field_validator

from ballastd.readiness import check_loopback_url
from ballastd.strict import StrictModel

__all__ = [
    "GENERATED",
    "PROMPTED",
    "VLLM_DEFAULT_SHARE",
    "MetricsSource",
    "OllamaModel",
    "OllamaReading",
    "VllmReading",
    "is_vllm_command",
    "kv_cache_reservation",
    "read_metrics",
    "tokens_since",
    "vllm_max_requests",
    "vllm_memory_share",
]

_MAX_REPLY = 4 * 1024 * 1024
_MAX_MODELS = 32
_MAX_NAME = 120
_OK_RE = re.compile(rb"HTTP/1\.[01] 200(?: |$)")
_LENGTH_RE = re.compile(rb"(?i)\r\ncontent-length:[ \t]*([^\r\n]*)")
_KEY_RE = re.compile(r"[\x21-\x7e]+")
_VARIABLE_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_NAME_RE = re.compile(r"[a-zA-Z_:][a-zA-Z0-9_:]*")
_TIME_RE = re.compile(r"-?[0-9]+")
GENERATED: Final = "vllm:generation_tokens_total"
PROMPTED: Final = "vllm:prompt_tokens_total"
_COUNTERS = (GENERATED, PROMPTED)
_REQUESTS = ("vllm:num_requests_running", "vllm:num_requests_waiting")
_FILLS = ("vllm:kv_cache_usage_perc", "vllm:gpu_cache_usage_perc")
_STARTED = "process_start_time_seconds"
_CACHE_INFO = "vllm:cache_config_info"
_CACHE_SIZE_RE = re.compile(r'(?:^|,)kv_cache_memory_bytes="([0-9]{1,18})"')
_CACHE_BLOCKS_RE = re.compile(r'(?:^|,)num_gpu_blocks="([0-9]{1,12})"')
_CACHE_FITS_RE = re.compile(r'(?:^|,)kv_cache_max_concurrency="([0-9]{1,9}(?:\.[0-9]{1,20})?)"')


class MetricsSource(StrictModel):
    kind: Literal["vllm", "ollama"]
    url: StrictStr
    """Base address on a loopback host; ``/metrics`` or ``/api/ps`` is added to it."""
    api_key_env: StrictStr | None = None
    """Variable of the daemon's environment with a key, sent as a bearer token to ``url`` only."""

    @field_validator("url")
    @classmethod
    def _base_address(cls, url: str) -> str:
        check_loopback_url(url, "metrics url")
        parts = urlsplit(url)
        if parts.path not in ("", "/") or "?" in url:
            raise ValueError("metrics url must be a base address without a path or query")
        return url

    @field_validator("api_key_env")
    @classmethod
    def _variable(cls, name: str | None) -> str | None:
        """ballastd's own tokens never go to a model server."""
        if name is None:
            return None
        if not _VARIABLE_RE.fullmatch(name):
            raise ValueError("api_key_env must be the name of an environment variable")
        if name.upper().startswith("BALLAST"):
            raise ValueError("api_key_env must not name a variable of ballastd")
        return name


@dataclass(frozen=True, slots=True)
class VllmReading:
    generated_tokens: float | None = None
    """Since the server started."""
    prompt_tokens: float | None = None
    running: float | None = None
    waiting: float | None = None
    kv_cache: float | None = None
    """Share in use, 0 to 1, of the fullest engine."""
    kv_cache_bytes: int | None = None
    """Size of the cache, if it was set in bytes and there is one engine."""
    conversation_bytes: int | None = None
    """What one conversation of the greatest length takes of it."""
    block_bytes: int | None = None
    """Size of one block. Some models need a block for each of ``--max-num-seqs``."""
    counters: frozenset[tuple[str, str, float]] = field(
        default=frozenset(), compare=False, repr=False
    )
    """Name, labels and value of each token counter, and when the server started if it says so.
    Two equal totals can hide an engine that worked and one that restarted."""


@dataclass(frozen=True, slots=True)
class OllamaModel:
    name: str
    bytes: int | None
    vram_bytes: int | None


@dataclass(frozen=True, slots=True)
class OllamaReading:
    models: tuple[OllamaModel, ...]


Reading = VllmReading | OllamaReading


@dataclass(frozen=True, slots=True)
class _Provider:
    path: str
    parse: Callable[[str], Reading]


def read_metrics(source: MetricsSource, timeout_s: float) -> Reading | None:
    """One blocking request within ``timeout_s``; ``None`` if there is no usable answer."""
    provider = _PROVIDERS[source.kind]
    try:
        key = _key(source.api_key_env)
        body = _get(source.url, provider.path, time.monotonic() + timeout_s, key)
        return provider.parse(body.decode("utf-8"))
    except (OSError, ValueError, RecursionError):
        return None


def _key(variable: str | None) -> str | None:
    if variable is None:
        return None
    key = os.environ.get(variable, "")
    if not _KEY_RE.fullmatch(key):
        raise ValueError(f"{variable} is not set to a usable key")
    return key


def _get(url: str, path: str, deadline: float, key: str | None = None) -> bytes:
    """HTTP/1.0, so that the body is plain and ends with the connection."""
    parts = urlsplit(url)
    host = parts.hostname or "127.0.0.1"
    port = parts.port or 80
    authority = f"[{host}]" if ":" in host else host
    request = (
        f"GET {path} HTTP/1.0\r\nHost: {authority}:{port}\r\n"
        "User-Agent: ballastd-metrics\r\nAccept: */*\r\n"
    )
    request += "\r\n" if key is None else f"Authorization: Bearer {key}\r\n\r\n"
    received = bytearray()
    with socket.create_connection((host, port), timeout=_left(deadline)) as sock:
        sock.sendall(request.encode("ascii"))
        while True:
            sock.settimeout(_left(deadline))
            chunk = sock.recv(65536)
            if not chunk:
                break
            received += chunk
            if len(received) > _MAX_REPLY:
                raise ValueError("the answer is too long")
    head, end, body = bytes(received).partition(b"\r\n\r\n")
    if not end or not _OK_RE.match(head.split(b"\r\n", 1)[0]):
        raise ValueError("no HTTP 200")
    if b"\r\ntransfer-encoding:" in head.lower():
        raise ValueError("unexpected transfer encoding")
    if any(int(length) != len(body) for length in _LENGTH_RE.findall(head)):
        raise ValueError("the answer is cut short")
    return body


def _left(deadline: float) -> float:
    left = deadline - time.monotonic()
    if left <= 0:
        raise TimeoutError("timed out")
    return left


def _vllm(text: str) -> VllmReading:
    """A figure of which any line cannot be read is left out as a whole: the rest of its
    lines could be zeros while the lost one says that a request is running."""
    found: dict[str, list[tuple[str, float]]] = {}
    broken: set[str] = set()
    for line in text.split("\n"):
        named = [name for name in (*_REQUESTS, *_COUNTERS, *_FILLS, _STARTED) if name in line]
        if not named or line.startswith("#"):
            continue
        sample = _sample(line)
        if sample is None:
            broken.update(named)
        else:
            name, labels, value = sample
            found.setdefault(name, []).append((labels, value))

    def values(name: str) -> list[float]:
        return [] if name in broken else [value for _, value in found.get(name, [])]

    def total(name: str) -> float | None:
        each = values(name)
        amount = sum(each)
        return amount if each and math.isfinite(amount) else None

    fill = values(_FILLS[0]) or values(_FILLS[1])
    size, one, block = _cache_size(text)
    return VllmReading(
        generated_tokens=total(_COUNTERS[0]),
        prompt_tokens=total(_COUNTERS[1]),
        running=total(_REQUESTS[0]),
        waiting=total(_REQUESTS[1]),
        kv_cache=max(fill) if fill and max(fill) <= 1 else None,
        kv_cache_bytes=size,
        conversation_bytes=one,
        block_bytes=block,
        counters=frozenset(
            (name, labels, value)
            for name in (*_COUNTERS, _STARTED)
            for labels, value in found.get(name, [])
        ),
    )


def _cache_size(text: str) -> tuple[int | None, int | None, int | None]:
    lines = [line for line in text.split("\n") if line.startswith(_CACHE_INFO + "{")]
    if len(lines) != 1 or (sample := _sample(lines[0])) is None:
        return None, None, None
    size, fits = _CACHE_SIZE_RE.search(sample[1]), _CACHE_FITS_RE.search(sample[1])
    if size is None or fits is None or not int(size[1]) or not float(fits[1]):
        return None, None, None
    blocks = _CACHE_BLOCKS_RE.search(sample[1])
    count = 0 if blocks is None else int(blocks[1])
    return (
        int(size[1]),
        max(1, round(int(size[1]) / float(fits[1]))),
        -(-int(size[1]) // count) if count else None,
    )


def tokens_since(
    before: VllmReading, now: VllmReading, kind: Literal["generated", "prompt"]
) -> float | None:
    """How many were counted in between; ``None`` if that is not certain. Every counter of
    each engine is compared, as the total can grow although one of them started again."""

    def split(reading: VllmReading) -> tuple[dict[tuple[str, str], float], set[tuple[str, float]]]:
        amounts = {(name, labels): v for name, labels, v in reading.counters if name != _STARTED}
        return amounts, {(labels, v) for name, labels, v in reading.counters if name == _STARTED}

    (was, was_started), (current, started) = split(before), split(now)
    if was.keys() != current.keys() or was_started != started:
        return None
    if any(current[series] < was[series] for series in was):
        return None
    totals = (
        (before.generated_tokens, now.generated_tokens)
        if kind == "generated"
        else (before.prompt_tokens, now.prompt_tokens)
    )
    figure = _COUNTERS[0] if kind == "generated" else _COUNTERS[1]
    grown = [current[series] - was[series] for series in was if series[0] == figure]
    return None if None in totals or not grown else sum(grown)


def _sample(line: str) -> tuple[str, str, float] | None:
    """Name, labels and amount of a line, in linear time; ``None`` if it has none."""
    head, brace, tail = line.partition("{")
    if brace:
        labels, end, rest = tail.rpartition("}")
        name = head.strip()
        fields = rest.split() if end else []
    else:
        labels = ""
        name, *fields = line.split()
    if len(fields) not in (1, 2) or not _NAME_RE.fullmatch(name):
        return None
    try:
        value = float(fields[0])
    except ValueError:
        return None
    if not (math.isfinite(value) and value >= 0) or not all(map(_TIME_RE.fullmatch, fields[1:])):
        return None
    return name, labels, value


def _ollama(text: str) -> OllamaReading:
    reply: object = json.loads(text)
    models = reply.get("models") if isinstance(reply, dict) else None
    if not isinstance(models, list):
        raise ValueError("no list of models")
    return OllamaReading(tuple(_ollama_models(models[:_MAX_MODELS])))


def _ollama_models(models: list[object]) -> Iterable[OllamaModel]:
    for model in models:
        if isinstance(model, dict) and isinstance(model.get("name"), str):
            model["name"].encode("utf-8")
            yield OllamaModel(
                name=model["name"][:_MAX_NAME],
                bytes=_size(model.get("size")),
                vram_bytes=_size(model.get("size_vram")),
            )


def _size(value: object) -> int | None:
    return value if type(value) is int and 0 <= value < 2**63 else None


_KV_FLAG = "--kv-cache-memory-bytes"
_SIZE_RE = re.compile(r"(\d+(?:\.\d+)?)([kKmMgGtT]|[KMGT]iB)?")


def _option(argv: Sequence[str], flag: str) -> str | None:
    """The value of the last ``flag`` in a command; ``_`` may stand for ``-``."""
    value = None
    for index, argument in enumerate(argv):
        name, joined, text = argument.partition("=")
        if name.startswith("--") and name.replace("_", "-") == flag:
            following = argv[index + 1] if index + 1 < len(argv) else ""
            value = text if joined else following
    return value


def vllm_max_requests(argv: Sequence[str]) -> int:
    """``--max-num-seqs`` of a command, else 256, the default of vLLM."""
    text = _option(argv, "--max-num-seqs") or ""
    return int(text) if re.fullmatch(r"[1-9][0-9]{0,8}", text) else 256


VLLM_DEFAULT_SHARE: Final = 0.92
"""Of ``--gpu-memory-utilization`` in vLLM 0.35, with a fixed KV cache. Older versions: 0.9."""

_VLLM_RE = re.compile(r"(?:.*/)?vllm(?:-openai)?(?:[:@][\w.:-]+)?|vllm\.entrypoints\..+")


def is_vllm_command(argv: Sequence[str]) -> bool:
    """Whether it runs ``vllm``, one of its modules, or a container image named so. A path right
    after an option (``--model-dir /models/vllm``) is the value of that option."""
    return any(
        _VLLM_RE.fullmatch(argument)
        and not (argument.startswith("/") and before.startswith("-") and "=" not in before)
        for before, argument in zip(("", *argv), argv, strict=False)
    )


def vllm_memory_share(argv: Sequence[str]) -> float | None:
    """The ``--gpu-memory-utilization`` a command names: recent versions of vLLM stop at the
    start unless this share of the device's memory is free. ``None`` if it names none."""
    try:
        share = float(_option(argv, "--gpu-memory-utilization") or "")
    except ValueError:
        return None
    return share if 0 < share <= 1 else None


def kv_cache_reservation(argv: Sequence[str]) -> int | None:
    """What vLLM's ``--kv-cache-memory-bytes`` in a command reserves, or ``None``.
    ``_`` may stand for ``-`` and the last one counts."""
    value = _option(argv, _KV_FLAG)
    return None if value is None else human_size(value)


def human_size(text: str) -> int | None:
    """A size as vLLM reads it: ``K M G T`` (and ``KiB`` ...) are powers of 1024 and take
    whole numbers, ``k m g t`` are powers of 1000. ``None`` if it is no size."""
    match = _SIZE_RE.fullmatch(text.strip())
    if match is None or len(match[1]) > 20:
        return None
    number, suffix = match.groups()
    power = 0 if suffix is None else "kmgt".index(suffix[0].lower()) + 1
    if suffix is not None and suffix.islower():
        amount = round(float(number) * 1000**power)
    elif "." in number:
        return None
    else:
        amount = int(number) * 1024**power
    return amount if 0 <= amount < 2**63 else None


_PROVIDERS: Mapping[str, _Provider] = {
    "vllm": _Provider("/metrics", _vllm),
    "ollama": _Provider("/api/ps", _ollama),
}
