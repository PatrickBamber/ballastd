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
        (["--log-config-file", "a.json"], ["--root-path=/v1"]),
        (["--enable-log-requests"], ["--no-enable-log-requests"]),
        (["--new-option=1"], ["--new_option", "1"]),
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
    assert serve("--model", "org/ignored") == named


@pytest.mark.parametrize(
    ("one", "other"),
    [
        (["python3.11", *MODULE[1:]], ["python3.14", *MODULE[1:]]),
        (["/venvA/bin/python", *MODULE[1:]], ["/venvB/bin/python", *MODULE[1:]]),
        (["/venvA/bin/vllm", "serve"], ["/venvB/bin/vllm", "serve"]),
        (["env", "/venvA/bin/vllm", "serve"], ["env", "/venvB/bin/vllm", "serve"]),
    ],
)
def test_another_installation_is_another_digest(one: list[str], other: list[str]) -> None:
    options = ["--model", "m"]
    assert digest([*one, *options]) != digest([*other, *options])
    assert digest([*one, *options]) == digest([*one, "--port", "1", *options])
    assert docker(*one, *options) != docker(*other, *options)


@pytest.mark.parametrize("flag", ["--config", "--model", "--dtype", "--revision", "--new"])
def test_blanks_of_a_text_count(flag: str) -> None:
    options = ["vllm", "serve", flag]
    assert digest([*options, "a"]) != digest([*options, "a "])
    assert digest([*options, "a"]) != digest([*options, " a"])
    assert digest(["vllm", "serve", "m"]) != digest(["vllm", "serve", "m "])


def test_blanks_around_a_number_do_not_count() -> None:
    assert serve("--max-model-len", " 4K ") == serve("--max-model-len", "4096")
    assert serve("--gpu-memory-utilization", " 0.5") == serve("--gpu-memory-utilization", "0.5")


@pytest.mark.parametrize(
    ("one", "other"),
    [
        (["-qawq"], ["-q", "gptq"]),
        (["--max-model", "1"], ["--max-model-len", "2"]),
        (["--enforce"], ["--no-enforce-eager"]),
    ],
)
def test_the_last_of_two_names_of_one_option_counts(one: list[str], other: list[str]) -> None:
    assert serve(*one, *other) != serve(*other, *one)
    assert serve(*one, *other) == serve(*one, "--port", "1", *other)


@pytest.mark.parametrize("flag", ["--config", "--chat-template", "--new", "--max-model-len"])
@pytest.mark.parametrize("prefix", ["-", "--"])
def test_a_value_of_vllm_that_begins_with_a_dash_counts(flag: str, prefix: str) -> None:
    for one, other in (("prod x", "preview x"), ("p1", "p2"), ("host x", "port x")):
        assert serve(flag, prefix + one) != serve(flag, prefix + other)
        assert serve(f"{flag}={prefix}{one}") != serve(f"{flag}={prefix}{other}")


def test_what_follows_the_end_of_the_options_counts() -> None:
    assert digest(["vllm", "serve", "--", "--host"]) != digest(["vllm", "serve", "--", "--port"])
    assert serve("--", "--enable-log-requests") != serve("--", "--disable-log-stats")


def test_of_the_environment_of_a_server_only_what_is_irrelevant_does_not_count() -> None:
    assert serve(env={"HF_TOKEN": "a", "VLLM_LOGGING_LEVEL": "DEBUG"}) == serve()
    cache = {"VLLM_CPU_KVCACHE_SPACE": "4"}
    assert serve(env=cache) != serve(env={"VLLM_CPU_KVCACHE_SPACE": "8"})
    assert serve(env=cache) != serve()
    assert digest(["env", "VLLM_CPU_KVCACHE_SPACE=4", *SERVE]) == serve(env=cache)
    assert digest(["/usr/bin/env", "HF_TOKEN=a", *SERVE]) == serve()


@pytest.mark.parametrize("length", [["--port", "1"], ["--disable-log-requests"]])
def test_what_follows_an_irrelevant_option_still_counts(length: list[str]) -> None:
    assert serve(*length, "one") != serve(*length, "two")
    assert serve(*length, "--max-model-len", "1") != serve(*length, "--max-model-len", "2")


def test_the_order_of_options_that_are_not_understood_counts() -> None:
    assert serve("--new", "--no-new") != serve("--no-new", "--new")
    assert serve("--new", "1", "--new", "2") != serve("--new", "2")
    whole, part = ["--hf-overrides", "{}"], ["--hf-overrides.a", "1"]
    assert serve(*whole, *part) != serve(*part, *whole)


@pytest.mark.parametrize(
    "launcher",
    [
        ["sh", "-c", 'n=$1; shift; exec "$@" --max-model-len "$n"', "x"],
        ["./start.sh", "--length"],
        ["conda", "run", "-n"],
        ["env", "-S", "./start.sh"],
        ["python", "start.py"],
        ["python", "-m", "start"],
    ],
)
def test_a_launcher_that_names_vllm_later_counts_in_full(launcher: list[str]) -> None:
    tail = [*SERVE, "--kv-cache-memory-bytes", "10G"]
    assert digest([*launcher, "4096", *tail]) != digest([*launcher, "8192", *tail])
    assert digest([*launcher, "1", *tail]) != digest([*launcher, "1", *tail, "--port", "1"])


def test_a_launcher_in_a_container_counts_in_full() -> None:
    wrapped = ["sh", "-c", "exec vllm", "4096", *SERVE]
    assert docker(*wrapped) != docker(*wrapped, "--port", "1")
    assert docker(*wrapped) != docker(*wrapped[:3], "8192", *SERVE)
    assert docker(*SERVE) == docker(*SERVE, "--port", "1")


@pytest.mark.parametrize(
    ("one", "other"),
    [
        (("-w", "/a"), ("-w", "/b")),
        (("-w=/a",), ("-w=/b",)),
        (("-w/a",), ("-w/b",)),
        (("--workdir", "/a"), ("--workdir=/b",)),
        (("-e", "VLLM_CPU_KVCACHE_SPACE=4"), ("-e", "VLLM_CPU_KVCACHE_SPACE=8")),
        (("--env-file", "/a"), ("--env-file", "/b")),
        (("--gpus", "1"), ("--gpus", "2")),
        (("--new-option", "1"), ("--new-option", "2")),
        (("-p", "1:1", "-w", "/a"), ("-p", "1:1", "-w", "/b")),
        (("-w", "/a"), ()),
        (("-w=", "-p1:1"), ("-w=", "-w/a")),
        (("--unknown", "-p", "-w", "/a"), ("--unknown", "-p", "-w", "/b")),
        (("--unknown", "-p1"), ("--unknown", "-p2")),
        (("-itv", "-prod:/m"), ("-itv", "-preview:/m")),
    ],
)
def test_an_option_of_docker_counts_unless_it_is_irrelevant(
    one: tuple[str, ...], other: tuple[str, ...]
) -> None:
    assert docker("--model", "./m", docker_args=one) != docker("--model", "./m", docker_args=other)


@pytest.mark.parametrize(
    "flag",
    [
        *("--env-file", "--volume", "-v", "--mount", "--workdir", "-w", "--env", "-e", "--gpus"),
        *("--shm-size", "--memory", "-m", "--ipc", "--runtime", "--device", "--user", "--unknown"),
    ],
)
def test_a_value_of_docker_that_begins_with_a_dash_is_no_option(flag: str) -> None:
    def ran(*args: str) -> str:
        return docker("--model", "m", docker_args=args)

    assert ran(flag, "-prod.env") != ran(flag, "-preview.env")
    assert ran(flag, "-it") != ran(flag, "-t")
    assert ran(flag, "-p", "-w", "/a") != ran(flag, "-p", "-w", "/b")
    assert ran(flag, "--publish", "--gpus", "1") != ran(flag, "--publish", "--gpus", "2")


def test_an_irrelevant_option_of_docker_takes_one_value_only() -> None:
    def ran(*args: str) -> str:
        return docker("--model", "m", docker_args=args)

    assert ran("--log-opt", "-w", "--gpus", "1") == ran("--gpus", "1")
    assert ran("--log-opt", "-w", "-w", "/a") != ran("--log-opt", "-w", "-w", "/b")


@pytest.mark.parametrize(
    "irrelevant",
    [
        ("-p", "8000:8000"),
        ("-p8000:8000",),
        ("--publish=8000:8000",),
        ("-it",),
        ("--label", "a=b"),
        ("-e", "HF_TOKEN=a"),
        ("--env=HF_TOKEN=a",),
    ],
)
def test_an_irrelevant_option_of_docker_does_not_count(irrelevant: tuple[str, ...]) -> None:
    args = ("-w", "/a", "--gpus", "1")
    assert docker("--model", "./m", docker_args=(*irrelevant, *args)) == docker(
        "--model", "./m", docker_args=args
    )
    assert docker("--model", "./m", docker_args=("--workdir=/a", "--gpus", "1")) == docker(
        "--model", "./m", docker_args=args
    )


def test_another_image_is_another_digest() -> None:
    argv = ["--model", "m"]
    assert digest(["vllm/vllm-openai:v1", *argv], driver="docker") != digest(
        ["vllm/vllm-openai:v2", *argv], driver="docker"
    )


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
        (["--kv-cache-dtype", "auto"], ["--kv-cache-dtype", "fp8"]),
        (["--num-gpu-blocks-override", "100"], ["--num-gpu-blocks-override", "200"]),
        (["--compilation-config", '{"a":1}'], ["--compilation-config", '{"a":2}']),
        (["-O1"], ["-O2"]),
        (["--not-yet-invented", "1"], ["--not-yet-invented", "2"]),
        (["--not-yet-invented"], []),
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


def test_of_a_container_of_vllm_no_port_counts() -> None:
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
    assert found == "5bb64a9220eb725eeac639ad92eadbeb19d665ea5e8b8c966953ef5f4b11ac79"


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
