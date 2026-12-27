"""Which launches count as the same configuration of a model server."""

from __future__ import annotations

import argparse
import itertools
from pathlib import Path
from typing import Any, NoReturn

import pytest
from hypothesis import given
from hypothesis import strategies as st
from pydantic import ValidationError

from ballastd.launchfingerprint import _IGNORED_DOCKER, _IGNORED_VALUED, LaunchFingerprint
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


CACHE = "VLLM_CPU_KVCACHE_SPACE"


@pytest.mark.parametrize("option", [("--env", "{}"), ("-e", "{}"), ("--env={}",), ("-e{}",)])
def test_the_order_in_which_a_container_gets_its_environment_counts(
    option: tuple[str, ...],
) -> None:
    def ran(given: str | None, docker_env: str | None, inline: str | None) -> str:
        args = () if docker_env is None else (f"{CACHE}={docker_env}",)
        return digest(
            [IMAGE, *([] if inline is None else ["env", f"{CACHE}={inline}"]), *SERVE],
            driver="docker",
            env={} if given is None else {CACHE: given},
            docker_args=tuple(word.format(*args) for word in option) if args else (),
        )

    values = (None, "4", "8")
    effective: dict[str, str | None] = {}
    for first, docker_env, inline in itertools.product(values, repeat=3):
        wins = next((v for v in (inline, docker_env, first) if v is not None), None)
        assert effective.setdefault(ran(first, docker_env, inline), wins) == wins
    assert ran("4", "8", None) != ran("4", "8", "4")


def test_the_order_of_two_variables_of_docker_counts() -> None:
    four, eight = ("-e", f"{CACHE}=4"), ("-e", f"{CACHE}=8")
    assert docker("--model", "m", docker_args=(*four, *eight)) != docker(
        "--model", "m", docker_args=(*eight, *four)
    )


def test_an_irrelevant_variable_before_a_server_in_a_container_does_not_count() -> None:
    assert docker("env", "HF_TOKEN=a", *SERVE) == docker(*SERVE)


def test_env_of_a_native_launch_replaces_its_variables() -> None:
    replaced = digest(["env", f"{CACHE}=8", *SERVE], env={CACHE: "4"})
    assert replaced == serve(env={CACHE: "8"})
    assert replaced != serve(env={CACHE: "4"})
    assert digest(["env", "PATH=/a", *SERVE]) != serve(env={"PATH": "/a"})


def test_a_program_that_is_only_called_env_counts_in_full() -> None:
    assert digest(["./env", *SERVE]) != digest(["./env", *SERVE, "--port", "1"])


VALUED = sorted(_IGNORED_VALUED)


@pytest.mark.parametrize("name", VALUED)
def test_an_irrelevant_option_hides_no_model(name: str) -> None:
    def ran(*options: str) -> str:
        return digest(["vllm", "serve", *options])

    flag = f"--{name}"
    assert ran(flag, "a", "m") != ran(f"{flag}=a", "m")
    assert ran(flag, "a", "m") != ran(flag, "a", "other")
    assert ran(f"{flag}=a", "m") != ran(f"{flag}=a", "other")
    assert ran(flag, "a", "-m x") != ran(f"{flag}=a", "-m x")
    assert ran(flag, "a", "--", "m") != ran(f"{flag}=a", "--", "m")
    assert ran(flag, "--", "m") != ran("--", "m")
    assert ran(flag, "a") == ran(f"{flag}=b") == ran()
    assert ran(f"{flag}=a", "m") == ran(f"{flag}=b", "m")
    assert ran("m", flag, "a") == ran("m", f"{flag}=b") == ran("m")


@pytest.mark.parametrize("flag", sorted(_IGNORED_DOCKER))
def test_an_irrelevant_option_of_docker_hides_nothing(flag: str) -> None:
    def ran(*args: str) -> str:
        return docker("--model", "m", docker_args=args)

    assert ran(flag, "a", "--gpus", "1") == ran(f"{flag}=a", "--gpus", "1") == ran("--gpus", "1")
    assert ran(flag, "a", "b") != ran(flag, "a")
    assert ran(flag, "a", "b") != ran(flag, "a", "c")


class _Parser(argparse.ArgumentParser):
    def error(self, message: str) -> NoReturn:
        raise ValueError(message)


def like_vllm(several: str | None) -> _Parser:
    """The kinds of options that vLLM has, read by the library that vLLM reads them with."""
    parser = _Parser(add_help=False)
    parser.add_argument("model_tag", nargs="?")
    parser.add_argument("--model")
    parser.add_argument("--quantization", "-q")
    parser.add_argument("--enforce-eager", action=argparse.BooleanOptionalAction)
    parser.add_argument("--lora-modules", nargs="+", action="append")
    parser.add_argument("--served-model-name", nargs=several)
    parser.add_argument("--enable-log-requests", action=argparse.BooleanOptionalAction)
    return parser


WORDS = (
    *("a", "b", "-q", "-qa", "-q b", "--quant", "--quantization=b", "--", "-", "-1"),
    *("--served-model-name", "--served-model-name=a", "--enable-log-requests"),
    *("--lora-modules", "--lora-modules=a", "--model", "--enforce-eager", "--no-enforce-eager"),
)


@pytest.mark.parametrize("several", [None, "?", "*", "+"])
def test_launches_with_one_digest_are_read_alike(several: str | None) -> None:
    """Of every short command line: what argparse makes of it, but for what is irrelevant."""
    parser = like_vllm(several)
    read: dict[str, tuple[dict[str, object], tuple[str, ...]]] = {}
    for length in range(4):
        for words in itertools.product(WORDS, repeat=length):
            try:
                found = vars(parser.parse_args(words))
            except ValueError:
                continue
            del found["served_model_name"], found["enable_log_requests"]
            found["model"] = found.pop("model_tag") or found["model"]
            same = read.setdefault(serve_only(words), (found, words))
            assert found == same[0], (words, same[1])
    assert len(read) > 500


def serve_only(words: tuple[str, ...]) -> str:
    return digest(["vllm", "serve", *words])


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
    assert serve(cwd=str(Path("/srv/a").absolute())) != serve(cwd=str(Path("/srv/b").absolute()))
    assert serve(cwd=str(Path("/srv/a").absolute())) != serve()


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
        {"cwd": str(Path("/srv").absolute())},
    ],
)
def test_of_a_script_every_argument_and_variable_counts(change: dict[str, Any]) -> None:
    assert digest(**{"argv": SCRIPT, **change}) != digest(SCRIPT)


def test_the_rules_are_pinned() -> None:
    found = serve("--max-model-len", "8K", "--gpu-memory-utilization", "0.5", "--enforce-eager")
    assert found == "555d46b807c1bd96f9c50d1fe9ecfa92ec06632cce25ebec493a15cc1a147066"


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
