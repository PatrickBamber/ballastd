"""Which launches count as the same configuration of a model server."""

from __future__ import annotations

from typing import Any

import pytest
from hypothesis import given
from hypothesis import strategies as st
from pydantic import ValidationError

from ballastd.launchfingerprint import LaunchFingerprint
from ballastd.workload import LaunchSpec

SERVE = ["vllm", "serve", "org/model"]
MODULE = ["python", "-m", "vllm.entrypoints.openai.api_server"]
IMAGE = "vllm/vllm-openai:latest"
SCRIPT = ["/bin/sh", "-c", "vllm serve M --max-model-len 4096"]
GIB = 2**30


def digest(argv: list[str], **launch: Any) -> str:
    return LaunchFingerprint.of(LaunchSpec(argv=tuple(argv), **launch)).digest


def serve(*options: str, **launch: Any) -> str:
    return digest([*SERVE, *options], **launch)


def docker(*options: str, docker_args: tuple[str, ...] = ()) -> str:
    return digest([IMAGE, *options], driver="docker", docker_args=docker_args)


@pytest.mark.parametrize(
    ("one", "other"),
    [
        (["--max-model-len=4096"], ["--max-model-len", "4096"]),
        (["--max_model_len", "4096"], ["--max-model-len", "4096"]),
        (["--max-model-len", "8K"], ["--max-model-len", "8192"]),
        (["--kv-cache-memory-bytes", "20G"], ["--kv-cache-memory-bytes", "20GiB"]),
        (["--kv-cache-memory-bytes", "20G"], ["--kv-cache-memory-bytes", str(20 * GIB)]),
        (["--gpu-memory-utilization", "0.50"], ["--gpu-memory-utilization", "0.5"]),
        (["--dtype", "half", "--dtype", "bfloat16"], ["--dtype", "bfloat16"]),
        (
            ["--dtype", "half", "--max-num-seqs", "8"],
            ["--max-num-seqs", "8", "--dtype", "half"],
        ),
        (["-tp", "2"], ["--tensor-parallel-size", "2"]),
        (["--gpu-memory-util", "0.5"], ["--gpu-memory-utilization", "0.5"]),
        (['--hf-overrides={"a": 1, "b": 2}'], ['--hf-overrides={"b":2,"a":1}']),
        (["--port", "8000"], ["--port", "8001"]),
        (["--host", "127.0.0.1"], []),
        (["--api-key", "one"], ["--api-key", "two"]),
        (["--served-model-name", "a"], ["--served-model-name", "b"]),
        (["--enforce-eager"], ["--enforce_eager"]),
    ],
)
def test_the_same_configuration_has_one_digest(one: list[str], other: list[str]) -> None:
    assert serve(*one) == serve(*other)


def test_the_model_may_be_named_in_any_of_the_ways_of_vllm() -> None:
    named = serve()
    assert digest(["vllm", "serve", "--model", "org/model"]) == named
    assert digest([*MODULE, "--model", "org/model"]) == named
    assert digest(["/opt/venv/bin/vllm", "serve", "org/model"]) == named
    assert serve("--model", "org/ignored") == named


def test_environment_does_not_count_for_a_server() -> None:
    assert serve(env={"HF_TOKEN": "a"}) == serve()


@pytest.mark.parametrize(
    ("one", "other"),
    [
        (["--max-model-len", "4096"], ["--max-model-len", "8192"]),
        (["--gpu-memory-utilization", "0.5"], ["--gpu-memory-utilization", "0.6"]),
        (["--kv-cache-memory-bytes", "8G"], ["--kv-cache-memory-bytes", "9G"]),
        (["--max-num-seqs", "8"], ["--max-num-seqs", "9"]),
        (["--dtype", "half"], ["--dtype", "bfloat16"]),
        (["--quantization", "awq"], ["--quantization", "gptq"]),
        (["-tp", "1"], ["-tp", "2"]),
        (["--max-model-len", "8k"], ["--max-model-len", "8K"]),
        (["--max-model-len", "4096"], []),
        (["--max-model-len", "-1"], ["--max-model-len", "4096"]),
        (["--enforce-eager"], []),
        (["--no-enforce-eager"], ["--enforce-eager"]),
        (["--max-", "4"], ["--max-", "5"]),
        (["--hf-overrides.a", "1"], ["--hf-overrides.a", "2"]),
        (["--hf-overrides.a", "1"], []),
    ],
)
def test_another_memory_option_is_another_digest(one: list[str], other: list[str]) -> None:
    assert serve(*one) != serve(*other)


def test_another_model_or_directory_is_another_digest() -> None:
    assert digest(["vllm", "serve", "org/other"]) != serve()
    assert serve(cwd="/srv/a") != serve(cwd="/srv/b")
    assert serve(cwd="/srv/a") != serve()


@pytest.mark.parametrize(
    ("one", "other"),
    [
        (("-v", "/a:/models"), ("-v", "/b:/models")),
        (("--volume=/a:/models",), ("--volume=/b:/models",)),
        (("--mount", "src=/a,dst=/models"), ("--mount", "src=/b,dst=/models")),
        (("-v/a:/models",), ("-v/b:/models",)),
        (("-itv", "/a:/models"), ("-itv", "/b:/models")),
    ],
)
def test_a_changed_mount_of_the_same_model_path_is_another_digest(
    one: tuple[str, ...], other: tuple[str, ...]
) -> None:
    assert docker("--model", "/models/m", docker_args=one) != docker(
        "--model", "/models/m", docker_args=other
    )


def test_of_a_container_of_vllm_only_the_mounts_of_docker_count() -> None:
    plain = docker("--model", "m")
    assert docker("--model", "m", docker_args=("-p", "8000:8000")) == plain
    assert docker("--model", "m", "--port", "1") == plain


def test_a_container_with_its_own_entry_point_counts_in_full() -> None:
    args = ("--entrypoint=/run.sh",)
    plain = docker("--model", "m", docker_args=args)
    assert docker("--model", "m", "--port", "1", docker_args=args) != plain
    assert docker("--model", "m", docker_args=(*args, "-p", "1:1")) != plain


@pytest.mark.parametrize(
    "change",
    [
        {"argv": [*SCRIPT, "--port", "1"]},
        {"argv": [*SCRIPT[:2], "vllm serve M --max-model-len 8192"]},
        {"argv": [*SCRIPT[:2], "vllm serve M --max-model-len 4096 --port 1"]},
        {"argv": ["/bin/bash", *SCRIPT[1:]]},
        {"env": {"PORT": "1"}},
        {"cwd": "/srv"},
    ],
)
def test_of_a_script_every_argument_and_variable_counts(change: dict[str, Any]) -> None:
    assert digest(**{"argv": SCRIPT, **change}) != digest(SCRIPT)


def test_the_rules_are_pinned() -> None:
    found = serve("--max-model-len", "8K", "--gpu-memory-utilization", "0.5", "--enforce-eager")
    assert found == "491020254493e3356ed5bdbdecc468facf1bcb5ab20ebd07a27ff5a48348edf8"


@pytest.mark.parametrize("value", ["", "a" * 63, "a" * 65, "A" * 64, "g" * 64, 1, None])
def test_a_malformed_digest_is_refused(value: object) -> None:
    with pytest.raises(ValidationError):
        LaunchFingerprint.model_validate({"digest": value})


OPTIONS = (
    ("--max-model-len", "4096"),
    ("--max-num-seqs", "8"),
    ("--dtype", "half"),
    ("--gpu-memory-utilization", "0.5"),
    ("--kv-cache-memory-bytes", "8G"),
    ("--tensor-parallel-size", "2"),
    ("--port", "8000"),
)


@given(st.permutations(OPTIONS), st.lists(st.booleans(), min_size=7, max_size=7))
def test_neither_order_nor_spelling_of_distinct_options_counts(
    options: list[tuple[str, str]], joined: list[bool]
) -> None:
    argv: list[str] = []
    for (flag, value), together in zip(options, joined, strict=True):
        argv += [f"{flag}={value}"] if together else [flag, value]
    assert serve(*argv) == serve(*(word for option in OPTIONS for word in option))


@pytest.mark.parametrize(
    "argv",
    [
        [*SERVE, *["--max-model-len"] * 20_000],
        [*SERVE, *(f"--hf-overrides.k{n}={n}" for n in range(20_000))],
        [*SERVE, "--hf-overrides", "[" * 100_000 + "]" * 100_000],
        [*SERVE, "--hf-overrides", '{"a":' + "9" * 100_000 + "}"],
        [*SERVE, "--max-model-len", "9" * 100_000],
        [*SERVE, "--max-num-seqs", "9" * 100_000 + "k"],
        [*SERVE, "--gpu-memory-utilization", "9" * 100_000],
    ],
    ids=["flags", "nested", "deep", "huge-json", "huge-size", "huge-decimal", "huge-number"],
)
def test_hostile_arguments_do_not_raise(argv: list[str]) -> None:
    assert len(digest(argv)) == 64


@pytest.mark.parametrize("argv", [SERVE, SCRIPT])
def test_surrogates_do_not_raise(argv: list[str]) -> None:
    launch = LaunchSpec.model_construct(
        argv=(*argv, "--dtype", "\udcff"), env={"A": "\ud800"}, cwd="/\udcff"
    )
    assert len(LaunchFingerprint.of(launch).digest) == 64
