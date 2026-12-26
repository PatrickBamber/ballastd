"""Property and fuzz tests for the ``ballastd`` and ``bcoord`` configuration parsers.

The random strategies keep nesting shallow, integers far below the float and digit limits,
and size texts without U+212A. Each of those extremes once crashed a parser and has a fixed
regression test at the end of this module.
"""

from __future__ import annotations

import copy
import json
import math
import os
import tempfile
from collections.abc import Callable, Mapping
from contextlib import suppress
from pathlib import Path
from typing import Any

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st
from pydantic import ValidationError

from ballastd.config import DaemonConfig, load_config
from ballastd.errors import ConfigError
from tests._coord_loader import load_coord_module

bcoord_config = load_coord_module("config")

KELVIN = "\u212a"
GIB = 2**30

FILE_SETTINGS = settings(
    max_examples=int(os.environ.get("BALLASTD_FUZZ_EXAMPLES", "60")), deadline=None
)
PURE_SETTINGS = settings(
    max_examples=int(os.environ.get("BALLASTD_FUZZ_EXAMPLES", "100")), deadline=None
)


def toml_string(text: str) -> str:
    return json.dumps(text, ensure_ascii=False).replace("\x7f", "\\u007f")


def toml_float(value: float) -> str:
    if math.isnan(value):
        return "nan"
    if math.isinf(value):
        return "inf" if value > 0 else "-inf"
    return repr(value)


def toml_value(value: object) -> str:
    if isinstance(value, bool):
        text = "true" if value else "false"
    elif isinstance(value, int):
        text = str(value)
    elif isinstance(value, float):
        text = toml_float(value)
    elif isinstance(value, str):
        text = toml_string(value)
    elif isinstance(value, Mapping):
        items = ", ".join(f"{toml_string(k)} = {toml_value(v)}" for k, v in value.items())
        text = "{" + items + "}"
    else:
        assert isinstance(value, list | tuple)
        text = "[" + ", ".join(toml_value(v) for v in value) + "]"
    return text


def toml_document(data: Mapping[str, object]) -> str:
    return "".join(f"{toml_string(k)} = {toml_value(v)}\n" for k, v in data.items())


def check_load_config(content: bytes) -> None:
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "ballastd.toml"
        path.write_bytes(content)
        with suppress(ConfigError, ValidationError):
            assert isinstance(load_config(path), DaemonConfig)


def check_parse(text: str) -> None:
    with suppress(bcoord_config.ConfigError):
        assert isinstance(bcoord_config.parse(text), bcoord_config.Config)


unicode_text = st.text(st.characters(exclude_categories=["Cs"]), max_size=200)

scalars = st.one_of(
    st.booleans(),
    st.integers(min_value=-(2**70), max_value=2**70),
    st.floats(allow_nan=True, allow_infinity=True),
    st.text(st.characters(exclude_categories=["Cs"], exclude_characters=KELVIN), max_size=20),
    st.sampled_from(
        ["", " ", "\x00", "a\nb", "16GiB", "1.5G", "process", "docker", "unified", "host", "auto"]
    ),
)

KNOWN_KEYS = [
    "state_dir",
    "api",
    "daemon",
    "auto_optimise",
    "ownership",
    "advanced",
    "topology",
    "pools",
    "domains",
    "workloads",
    "policies",
    "name",
    "id",
    "kind",
    "pool",
    "launch",
    "argv",
    "charges",
    "depends_on",
    "readiness",
    "metrics",
    "host",
    "port",
    "allowed_origins",
    "capacity_bytes",
    "floor_bytes",
]

keys = st.one_of(
    st.sampled_from(KNOWN_KEYS),
    st.text(st.characters(exclude_categories=["Cs"]), max_size=8),
)

values = st.recursive(
    scalars,
    lambda inner: st.one_of(st.lists(inner, max_size=4), st.dictionaries(keys, inner, max_size=4)),
    max_leaves=20,
)

documents = st.dictionaries(keys, values, max_size=6)


@FILE_SETTINGS
@given(content=st.binary(max_size=200))
def test_load_config_survives_arbitrary_bytes(content: bytes) -> None:
    check_load_config(content)


@FILE_SETTINGS
@given(text=unicode_text)
def test_load_config_survives_arbitrary_text(text: str) -> None:
    check_load_config(text.encode("utf-8"))


@FILE_SETTINGS
@given(data=documents)
def test_load_config_survives_arbitrary_toml(data: dict[str, Any]) -> None:
    check_load_config(toml_document(data).encode("utf-8"))


@PURE_SETTINGS
@given(data=documents)
def test_daemon_config_rejects_arbitrary_dicts_cleanly(data: dict[str, Any]) -> None:
    with suppress(ValidationError):
        DaemonConfig.model_validate(data)


def base_config() -> dict[str, Any]:
    return {
        "state_dir": "state",
        "api": {},
        "daemon": {},
        "topology": {
            "pools": [
                {"id": "unified", "kind": "unified", "capacity_bytes": 64 * GIB, "floor_bytes": GIB}
            ],
            "domains": [
                {"id": "host", "kind": "host", "pool": "unified"},
                {"id": "gpu0", "kind": "device", "pool": "unified"},
            ],
        },
        "workloads": [
            {"name": "a", "launch": {"argv": ["serve"]}, "charges": {"host": GIB}},
            {"name": "b", "launch": {"argv": ["serve"]}, "charges": {"gpu0": GIB}},
        ],
        "policies": {},
    }


KeyPath = tuple[str | int, ...]


def paths_of(node: object, prefix: KeyPath = ()) -> list[KeyPath]:
    found: list[KeyPath] = []
    if isinstance(node, dict):
        for key, child in node.items():
            found.append((*prefix, key))
            found.extend(paths_of(child, (*prefix, key)))
    elif isinstance(node, list):
        for index, child in enumerate(node):
            found.append((*prefix, index))
            found.extend(paths_of(child, (*prefix, index)))
    return found


def replaced(path: KeyPath, value: object) -> dict[str, Any]:
    data = base_config()
    node: Any = data
    for part in path[:-1]:
        node = node[part]
    node[path[-1]] = copy.deepcopy(value)
    return data


mutations = st.tuples(st.sampled_from(paths_of(base_config())), values)


@PURE_SETTINGS
@given(mutation=mutations)
def test_daemon_config_survives_a_mutated_valid_dict(mutation: tuple[KeyPath, object]) -> None:
    with suppress(ValidationError):
        DaemonConfig.model_validate(replaced(*mutation))


@FILE_SETTINGS
@given(mutation=mutations)
def test_load_config_survives_a_mutated_valid_file(mutation: tuple[KeyPath, object]) -> None:
    check_load_config(toml_document(replaced(*mutation)).encode("utf-8"))


def test_base_config_is_valid() -> None:
    assert DaemonConfig.model_validate(base_config()).workloads[0].name == "a"


@pytest.mark.parametrize(
    ("path", "value", "message"),
    [
        (("surprise",), 1, "Extra inputs are not permitted"),
        (("api", "surprise"), 1, "Extra inputs are not permitted"),
        (("state_dir",), "a\x00b", "should match pattern"),
        (("state_dir",), 3, "valid string"),
        (("api", "port"), -1, "greater than or equal to 1"),
        (("api", "port"), 2**70, "less than or equal to 65535"),
        (("api", "host"), " 127.0.0.1", "whitespace"),
        (("api", "host"), "local host", "whitespace"),
        (("api", "allowed_origins"), ["https://a.example/"], "is not an origin"),
        (("daemon", "sweep_interval_s"), math.nan, "finite number|greater than or equal"),
        (("daemon", "sweep_interval_s"), math.inf, "finite number|less than or equal"),
        (("daemon", "eviction_cooldown_s"), -math.inf, "finite number|greater than or equal"),
        (("workloads", 1, "name"), "a", "workload names must be unique"),
        (("workloads", 0, "depends_on"), ["a"], "goes round in a circle"),
        (("workloads", 0, "depends_on"), ["nobody"], "depends on unknown workloads"),
        (("workloads", 0, "charges"), {"nowhere": 1}, "charges unknown domains"),
        (("workloads", 0, "charges"), {"host": 64 * GIB}, "more than capacity minus floor"),
        (("workloads", 0, "charges"), {"host": -1}, "greater than or equal to 0"),
        (("policies",), {"nobody": {}}, "policies name unknown workloads"),
        (("topology", "pools", 0, "floor_bytes"), 64 * GIB, "below capacity_bytes"),
    ],
)
def test_daemon_config_names_the_problem(path: KeyPath, value: object, message: str) -> None:
    with pytest.raises(ValidationError, match=message):
        DaemonConfig.model_validate(replaced(path, value))


def test_daemon_config_rejects_a_dependency_cycle_of_two() -> None:
    data = base_config()
    data["workloads"][0]["depends_on"] = ["b"]
    data["workloads"][1]["depends_on"] = ["a"]
    with pytest.raises(ValidationError, match="goes round in a circle"):
        DaemonConfig.model_validate(data)


identifiers = st.from_regex(r"[a-z0-9][a-z0-9._:-]{0,20}", fullmatch=True)
words = st.from_regex(r"[A-Za-z0-9_][A-Za-z0-9_ .-]{0,19}", fullmatch=True)
seconds = st.floats(min_value=1.0, max_value=3600.0)
argument = st.text(st.characters(exclude_categories=["Cs"], exclude_characters="\x00"), min_size=1)
directories = st.from_regex(r"[a-z0-9_]{1,10}(/[a-z0-9_]{1,10}){0,2}", fullmatch=True)


@st.composite
def valid_workload(
    draw: st.DrawFn, name: str, earlier: list[str], domains: list[str]
) -> dict[str, Any]:
    driver = draw(st.sampled_from(["process", "docker"]))
    launch: dict[str, Any] = {
        "argv": draw(st.lists(argument, min_size=1, max_size=3)),
        "env": draw(
            st.dictionaries(
                st.from_regex(r"[A-Za-z_][A-Za-z0-9_]{0,10}", fullmatch=True),
                words,
                max_size=2,
            )
        ),
    }
    if driver == "docker":
        launch["docker_args"] = draw(st.sampled_from([[], ["--gpus", "all"], ["-p8000:8000"]]))
    workload: dict[str, Any] = {
        "name": name,
        "driver": driver,
        "launch": launch,
        "charges": draw(st.dictionaries(st.sampled_from(domains), st.integers(0, GIB), min_size=1)),
        "startup_timeout_s": draw(st.floats(min_value=400.0, max_value=900.0)),
        "stop_grace_s": draw(seconds),
        "depends_on": draw(st.lists(st.sampled_from(earlier), unique=True)) if earlier else [],
    }
    if draw(st.booleans()):
        workload["description"] = draw(words)
    if draw(st.booleans()):
        workload["placement_group"] = name
        workload["placement_targets"] = draw(st.sampled_from([[], ["a" * 64]]))
    if draw(st.booleans()):
        workload["ttl_s"] = draw(seconds)
        workload["idle_ttl_s"] = draw(seconds)
    probe = draw(st.sampled_from([None, "http", "tcp"]))
    if probe == "http":
        workload["readiness"] = {"kind": "http", "url": "http://127.0.0.1:8000/health"}
    elif probe == "tcp":
        workload["readiness"] = {"kind": "tcp", "port": draw(st.integers(1, 65535))}
    return workload


@st.composite
def valid_data(draw: st.DrawFn) -> dict[str, Any]:
    capacity = draw(st.integers(min_value=64 * GIB, max_value=2**50))
    topology: dict[str, Any] = copy.deepcopy(base_config()["topology"])
    topology["pools"][0]["capacity_bytes"] = capacity
    names = draw(st.lists(identifiers, unique=True, max_size=3))
    workloads = [
        draw(valid_workload(name, names[:index], ["host", "gpu0"]))
        for index, name in enumerate(names)
    ]
    api: dict[str, Any] = {
        "host": draw(st.sampled_from(["127.0.0.1", "::1", "localhost"])),
        "port": draw(st.integers(1, 65535)),
        "allowed_origins": draw(
            st.sampled_from([[], ["https://ballast.example"], ["http://[::1]:8080"]])
        ),
        "links": draw(st.booleans()),
    }
    if draw(st.booleans()):
        api["links_dir"] = draw(directories)
    data: dict[str, Any] = {
        "state_dir": draw(directories),
        "api": api,
        "daemon": {
            "display_name": draw(words),
            "driver": draw(st.sampled_from(["process", "demo", "fake"])),
            "cgroup_parent": draw(st.sampled_from(["auto", "/ballast"])),
            "sweep_interval_s": draw(seconds),
            "eviction_cooldown_s": draw(st.floats(min_value=0.0, max_value=86400.0)),
            "psi_guard": draw(st.booleans()),
        },
        "auto_optimise": {
            "cooldown_s": draw(st.floats(min_value=10.0, max_value=86400.0)),
            "stops_per_pass": draw(st.integers(1, 10)),
        },
        "ownership": {"detect": draw(st.booleans()), "required": draw(st.booleans())},
        "advanced": {"commit_guard": draw(st.booleans())},
        "topology": topology,
        "workloads": workloads,
    }
    if names:
        data["policies"] = draw(
            st.dictionaries(
                st.sampled_from(names),
                st.fixed_dictionaries(
                    {"priority": st.integers(-1000, 1000), "evictable": st.booleans()}
                ),
            )
        )
    return data


@PURE_SETTINGS
@given(data=valid_data())
def test_valid_daemon_config_round_trips_through_dump(data: dict[str, Any]) -> None:
    config = DaemonConfig.model_validate(data)
    assert DaemonConfig.model_validate(config.model_dump()) == config


@FILE_SETTINGS
@given(data=valid_data())
def test_valid_daemon_config_round_trips_through_toml(data: dict[str, Any]) -> None:
    config = DaemonConfig.model_validate(data)
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "ballastd.toml"
        dumped = config.model_dump(mode="json", exclude_none=True)
        path.write_bytes(toml_document(dumped).encode("utf-8"))
        loaded = load_config(path)
        base = path.parent.resolve()
    expected = config.model_dump()
    expected["state_dir"] = str((base / config.state_dir).absolute())
    if config.api.links_dir is not None:
        expected["api"]["links_dir"] = str((base / config.api.links_dir).absolute())
    assert loaded == DaemonConfig.model_validate(expected)


@PURE_SETTINGS
@given(text=unicode_text.filter(lambda text: KELVIN not in text))
def test_bcoord_parse_survives_arbitrary_text(text: str) -> None:
    check_parse(text)


SECTIONS = {
    "weights": ["latency", "batch", "benchmark"],
    "memory": ["headroom"],
    "wait": ["longest_s"],
    "limits": ["allowed"],
    "macos": ["batch"],
    "jobs": [
        "keep_s",
        "keep_finished",
        "active",
        "output",
        "shown",
        "wait_s",
        "grace_s",
        "end_leftovers",
        "thread_env",
        "wake",
        "wake_command",
        "notify",
        "webhook",
        "webhook_remote",
        "notify_attempts",
        "notify_timeout_s",
        "notify_pause_s",
    ],
}

bcoord_sections = st.fixed_dictionaries(
    {},
    optional={
        name: st.one_of(
            st.dictionaries(st.one_of(st.sampled_from(known), keys), values, max_size=4),
            scalars,
        )
        for name, known in SECTIONS.items()
    },
)


@PURE_SETTINGS
@given(data=st.one_of(documents, bcoord_sections))
def test_bcoord_parse_survives_arbitrary_toml(data: dict[str, Any]) -> None:
    check_parse(toml_document(data))


@FILE_SETTINGS
@given(content=st.binary(max_size=200))
def test_bcoord_load_survives_arbitrary_bytes(content: bytes) -> None:
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "config.toml"
        path.write_bytes(content)
        with suppress(bcoord_config.ConfigError):
            assert isinstance(bcoord_config.load(path), bcoord_config.Config)


size_texts = st.one_of(
    st.text(st.characters(exclude_characters=KELVIN), max_size=50),
    st.from_regex(r"\s?\d{1,20}(\.\d{1,5})?\s?[KMGTkmgt]?(iB|B|ib|b)?\s?", fullmatch=True),
)


@PURE_SETTINGS
@given(text=size_texts.filter(lambda text: KELVIN not in text))
def test_bcoord_size_returns_a_count_or_value_error(text: str) -> None:
    try:
        result = bcoord_config.size(text)
    except ValueError:
        return
    assert type(result) is int
    assert result >= 0


sizes = st.tuples(st.integers(1024, 2**20), st.sampled_from(["", "K"])).map(
    lambda pair: (f"{pair[0]}{pair[1]}", pair[0] * (1024 if pair[1] else 1))
)


@PURE_SETTINGS
@given(
    weight=st.integers(1, 10_000),
    headroom=sizes,
    longest=st.integers(0, 10**9),
    allowed=st.booleans(),
    batch=st.sampled_from(["background", "utility", "nice"]),
    keep=st.integers(60, 31_536_000),
    active=st.integers(1, 1000),
    output=sizes,
    grace=st.floats(min_value=0.1, max_value=3600.0),
    wake=st.booleans(),
)
def test_valid_bcoord_config_keeps_its_values(
    *,
    weight: int,
    headroom: tuple[str, int],
    longest: int,
    allowed: bool,
    batch: str,
    keep: int,
    active: int,
    output: tuple[str, int],
    grace: float,
    wake: bool,
) -> None:
    config = bcoord_config.parse(
        toml_document(
            {
                "weights": {"batch": weight},
                "memory": {"headroom": headroom[0]},
                "wait": {"longest_s": longest},
                "limits": {"allowed": allowed},
                "macos": {"batch": batch},
                "jobs": {
                    "keep_s": keep,
                    "active": active,
                    "output": output[0],
                    "grace_s": grace,
                    "wake": wake,
                    "thread_env": "A_THREAD, B_THREAD",
                },
            }
        )
    )
    assert config.enabled
    assert config.weights == {"latency": 300, "batch": weight, "benchmark": 300}
    assert config.headroom_bytes == headroom[1]
    assert config.longest_wait_s == longest
    assert config.limits_allowed is allowed
    assert config.macos_batch == batch
    assert config.jobs.keep_s == keep
    assert config.jobs.active == active
    assert config.jobs.output_bytes == output[1]
    assert config.jobs.grace_s == grace
    assert config.jobs.wake is wake
    assert config.jobs.thread_env == ("A_THREAD", "B_THREAD")


@pytest.mark.parametrize(
    ("text", "message"),
    [
        ("surprise = 1", "unknown keys"),
        ("weights = 1", "is no table"),
        *((f"[{name}]\nsurprise = 1", "unknown keys") for name in SECTIONS),
        ("[weights]\nbatch = 0", "from 1 to 10000"),
        ("[weights]\nbatch = 10001", "from 1 to 10000"),
        ("[weights]\nbatch = nan", "from 1 to 10000"),
        ("[wait]\nlongest_s = -1", "number of seconds"),
        ("[wait]\nlongest_s = nan", "number of seconds"),
        ("[wait]\nlongest_s = inf", "number of seconds"),
        ("[jobs]\nkeep_s = nan", "keep_s has to be"),
        ("[jobs]\ngrace_s = inf", "grace_s has to be"),
        ("[jobs]\nactive = 1001", "active has to be"),
        ("[jobs]\nactive = 1.5", "active has to be"),
        ("[jobs]\noutput = '1'", "output has to be"),
        ('[jobs]\nthread_env = "API_TOKEN"', "secret"),
        ('[jobs]\nthread_env = "MY_KEY"', "secret"),
        ('[jobs]\nthread_env = "1BAD"', "names of variables"),
        ('[macos]\nbatch = "fast"', "batch has to be one of"),
    ],
)
def test_bcoord_config_names_the_problem(text: str, message: str) -> None:
    with pytest.raises(bcoord_config.ConfigError, match=message):
        bcoord_config.parse(text)


DEEP = 5000
DEEP_ARRAY = "a = " + "[" * DEEP + "]" * DEEP
DEEP_TABLE = "a = " + "{b = " * DEEP + "1" + "}" * DEEP
LONG_INTEGER = "a = 1" + "0" * 5000
HUGE = "1" + "0" * 400


@pytest.mark.parametrize(
    ("call", "text"),
    [
        pytest.param(bcoord_config.size, "1" + KELVIN, id="size-kelvin"),
        pytest.param(
            bcoord_config.parse, f'[memory]\nheadroom = "1{KELVIN}"', id="headroom-kelvin"
        ),
        *(
            pytest.param(call, text, id=name)
            for name, call, text in (
                ("size-huge", bcoord_config.size, "9" * 400),
                ("headroom-huge", bcoord_config.parse, f'[memory]\nheadroom = "{HUGE}"'),
                ("output-huge", bcoord_config.parse, f'[jobs]\noutput = "{HUGE}"'),
                ("longest-huge", bcoord_config.parse, f"[wait]\nlongest_s = {HUGE}"),
                ("keep-huge", bcoord_config.parse, f"[jobs]\nkeep_s = {HUGE}"),
                ("active-huge", bcoord_config.parse, f"[jobs]\nactive = {HUGE}"),
            )
        ),
    ],
)
def test_bcoord_known_crashes(call: Callable[[str], object], text: str) -> None:
    with pytest.raises((ValueError, bcoord_config.ConfigError)):
        call(text)


@pytest.mark.parametrize(
    "text",
    [
        pytest.param(DEEP_ARRAY, id="deep-array"),
        pytest.param(DEEP_TABLE, id="deep-table"),
        pytest.param(LONG_INTEGER, id="long-integer"),
    ],
)
def test_bcoord_parse_known_toml_crashes(text: str) -> None:
    with pytest.raises(bcoord_config.ConfigError):
        bcoord_config.parse(text)


@pytest.mark.parametrize(
    "text",
    [
        pytest.param(DEEP_ARRAY, id="deep-array"),
        pytest.param(DEEP_TABLE, id="deep-table"),
        pytest.param(LONG_INTEGER, id="long-integer"),
    ],
)
def test_load_config_known_toml_crashes(tmp_path: Path, text: str) -> None:
    path = tmp_path / "ballastd.toml"
    path.write_bytes(text.encode("utf-8"))
    with pytest.raises((ConfigError, ValidationError)) as caught:
        load_config(path)
    assert not isinstance(caught.value, RecursionError)


def test_bcoord_size_keeps_large_byte_counts_exact() -> None:
    assert bcoord_config.size("9007199254740993") == 9007199254740993
    assert bcoord_config.size("9007199254740993.0") == 9007199254740993
    assert bcoord_config.size("9223372036854775807.0") == 9223372036854775807
    assert bcoord_config.size("0.99999999999999999") == 0
