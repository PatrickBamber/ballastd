"""``ballast guard``: what a command asks for, and the same command with fewer workers."""

from __future__ import annotations

import pytest

from ballastd.guard.caps import plan
from ballastd.guard.model import TreeKind

CPUS = 16
_LOGIN = "user:token"


def capped(command: str, workers: int = 3, **env: str) -> tuple[str, dict[str, str]]:
    argv, out = plan(command.split(), env, cpus=CPUS).apply(workers)
    return " ".join(argv), out


@pytest.mark.parametrize(
    ("command", "asked", "out"),
    [
        ("pytest -n 8 tests", 8, "pytest -n 3 tests"),
        ("pytest -n8", 8, "pytest -n3"),
        ("pytest -n=8", 8, "pytest -n=3"),
        ("pytest -qn8", 8, "pytest -qn3"),
        ("pytest --numprocesses=8", 8, "pytest --numprocesses=3"),
        ("pytest --numprocesses 8", 8, "pytest --numprocesses 3"),
        ("pytest -n auto", CPUS, "pytest -n 3"),
        ("pytest -n logical", CPUS, "pytest -n 3"),
        ("pytest -n auto --maxprocesses=6", 6, "pytest -n 3 --maxprocesses=3"),
        ("pytest -n 2", 2, "pytest -n 2"),
        ("pytest -n0", 1, "pytest -n0"),
        ("pytest", 1, "pytest"),
        ("pytest -k -n8", 1, "pytest -k -n8"),
        ("pytest -qk -n8", 1, "pytest -qk -n8"),
        ("pytest -- -n 8", 1, "pytest -- -n 8"),
        ("py.test -n 8", 8, "py.test -n 3"),
        ("python -m pytest -n 8", 8, "python -m pytest -n 3"),
        ("python3.12 -X dev -m pytest -n 8", 8, "python3.12 -X dev -m pytest -n 3"),
        ("py -3.11 -m pytest -n 8", 8, "py -3.11 -m pytest -n 3"),
        ("uv run pytest -n 8", 8, "uv run pytest -n 3"),
        (
            "uv run --with x --python 3.11 pytest -n 8",
            8,
            "uv run --with x --python 3.11 pytest -n 3",
        ),
        ("uv run -- pytest -n 8", 8, "uv run -- pytest -n 3"),
        ("uv run -m pytest -n 8", 8, "uv run -m pytest -n 3"),
        ("poetry run pytest -n 8", 8, "poetry run pytest -n 3"),
        ("time nice -n 10 pytest -n 8", 8, "time nice -n 10 pytest -n 3"),
        ("env A=1 pytest.exe -n 8", 8, "env A=1 pytest.exe -n 3"),
        ("make -j8 all", 8, "make -j3 all"),
        ("make -j 8 all", 8, "make -j 3 all"),
        ("make -j all", CPUS, "make -j3 all"),
        ("make --jobs all", CPUS, "make --jobs=3 all"),
        ("make --jobs=8", 8, "make --jobs=3"),
        ("make -kj8", 8, "make -kj3"),
        ("make -C -j8", 1, "make -C -j8"),
        ("make all", 1, "make all"),
        ("gmake -j1", 1, "gmake -j1"),
        ("ninja", CPUS, "ninja -j3"),
        ("ninja -j0", 4096, "ninja -j3"),
        ("cargo build -j8", 8, "cargo build -j3"),
        ("cargo +nightly test --jobs 8", 8, "cargo +nightly test --jobs 3"),
        ("cargo nextest run -j -1", CPUS - 1, "cargo nextest run -j 3"),
        ("cargo test -- -j8", CPUS, "cargo test -- -j8"),
        ("cargo fmt", None, "cargo fmt"),
        ("tox", 1, "tox"),
        ("tox -p 8", 8, "tox -p 3"),
        ("tox -pauto", CPUS, "tox -p3"),
        ("tox p", CPUS, "tox p -p 3"),
        ("npx jest --maxWorkers=50%", 8, "npx jest --maxWorkers=3"),
        ("npx --yes jest -w 8", 8, "npx --yes jest -w 3"),
        ("jest a.test.js", CPUS, "jest --maxWorkers=3 a.test.js"),
        ("jest -i", 1, "jest -i"),
        ("vitest run", CPUS, "vitest --maxWorkers=3 run"),
        ("cmake --build out -j 8", 8, "cmake --build out -j 3"),
        ("cmake --build out --parallel", CPUS, "cmake --build out --parallel=3"),
        ("cmake -S . -B out", None, "cmake -S . -B out"),
        ("go test -p 8 ./...", None, "go test -p 8 ./..."),
        ("python train.py -n 8", None, "python train.py -n 8"),
    ],
)
def test_workers_are_found_and_only_lowered(command: str, asked: int | None, out: str) -> None:
    assert plan(command.split(), {}, cpus=CPUS).workers == asked
    assert capped(command)[0] == out


@pytest.mark.parametrize(
    ("command", "kind", "program"),
    [
        ("uv run python -m pytest", TreeKind.TEST_RUNNER, "python"),
        ("make", TreeKind.COMPILER, "make"),
        ("C:\\tools\\Node.EXE app.js", TreeKind.NODE, "node"),
        ("/srv/bin/llama-server -m x", TreeKind.MODEL_SERVER, "llama-server"),
        ("./render.sh", TreeKind.OTHER, "render.sh"),
    ],
)
def test_the_program_behind_the_wrappers(command: str, kind: TreeKind, program: str) -> None:
    found = plan(command.split(), {}, cpus=CPUS)
    if command.startswith("uv run python"):
        program = "pytest"
    assert (found.kind, found.program) == (kind, program)


def test_the_environment_is_only_lowered() -> None:
    env = capped("./build.sh", 3)[1]
    assert env["PYTEST_XDIST_AUTO_NUM_WORKERS"] == "3"
    assert env["CARGO_BUILD_JOBS"] == env["RUST_TEST_THREADS"] == "3"
    assert env["CMAKE_BUILD_PARALLEL_LEVEL"] == env["VITEST_MAX_WORKERS"] == "3"
    assert "MAKEFLAGS" not in env
    assert "PYTEST_ADDOPTS" not in env
    assert "GOMAXPROCS" not in env
    low = capped("./build.sh", 3, CARGO_BUILD_JOBS="2", PYTEST_XDIST_AUTO_NUM_WORKERS="1")[1]
    assert (low["CARGO_BUILD_JOBS"], low["PYTEST_XDIST_AUTO_NUM_WORKERS"]) == ("2", "1")
    assert plan(["x"], {}, cpus=2).apply(8)[1]["CARGO_BUILD_JOBS"] == "2"


@pytest.mark.parametrize(
    ("before", "after"),
    [
        ("-j8", "-j3"),
        ("ks -j", "ks -j3"),
        ("--jobs=2", "--jobs=2"),
        ("-k", "-k"),
        ("-j8 --jobserver-auth=3,4", "-j8 --jobserver-auth=3,4"),
    ],
)
def test_makeflags(before: str, after: str) -> None:
    assert capped("./x", 3, MAKEFLAGS=before)[1]["MAKEFLAGS"] == after


def test_pytest_addopts_counts_and_is_lowered() -> None:
    found = plan(["pytest"], {"PYTEST_ADDOPTS": "-q -n 8"}, cpus=CPUS)
    assert found.workers == 8
    argv, env = found.apply(3)
    assert argv == ["pytest"]
    assert env["PYTEST_ADDOPTS"] == "-q -n 3"


def test_an_assignment_in_the_command_is_lowered_where_it_stands() -> None:
    argv = ["env", "PYTEST_ADDOPTS=-n 8", "CARGO_BUILD_JOBS=12", "pytest"]
    found = plan(argv, {}, cpus=CPUS)
    assert found.workers == 8
    out, env = found.apply(3)
    assert out == ["env", "PYTEST_ADDOPTS=-n 3", "CARGO_BUILD_JOBS=3", "pytest"]
    assert env["PYTEST_ADDOPTS"] == "-n 3"


@pytest.mark.parametrize(
    "command",
    [
        f"npx --registry https://{_LOGIN}@host.example jest -w 8",
        f"uv run --default-index https://{_LOGIN}@host.example pytest -n 8",
        f"npx --unknown https://{_LOGIN}@host.example jest",
        "uv run --unknown user:token pytest",
    ],
)
def test_no_part_of_an_argument_becomes_the_program(command: str) -> None:
    found = plan(command.split(), {}, cpus=CPUS)
    assert found.program in (None, "jest", "pytest")
    assert "token" not in str(found.program)


@pytest.mark.parametrize(
    ("command", "out"),
    [
        ("pnpm exec jest -w 8", "pnpm exec jest -w 3"),
        ("yarn vitest run", "yarn vitest --maxWorkers=3 run"),
        ("pnpm run build -- -j8", "pnpm run build -- -j8"),
        ("yarn exec make -j8", "yarn exec make -j3"),
    ],
)
def test_the_node_package_managers(command: str, out: str) -> None:
    assert capped(command)[0] == out


@pytest.mark.parametrize("argv", [["pytest", "-n", "auto"], ["pytest", "-n", "logical"]])
def test_a_number_of_the_user_behind_auto_is_never_raised(argv: list[str]) -> None:
    found = plan(argv, {"PYTEST_XDIST_AUTO_NUM_WORKERS": "2"}, cpus=CPUS)
    assert found.workers == 2
    out, env = found.apply(3)
    assert out == argv
    assert env["PYTEST_XDIST_AUTO_NUM_WORKERS"] == "2"
    out, env = found.apply(1)
    assert out == ["pytest", "-n", "1"]
    assert env["PYTEST_XDIST_AUTO_NUM_WORKERS"] == "1"


def test_arguments_are_never_split() -> None:
    argv = ["bash", "-c", "pytest -n 8 'a b'"]
    assert plan(argv, {}, cpus=CPUS).apply(2)[0] == argv


@pytest.mark.parametrize(
    ("command", "out"),
    [
        ("make -j all", "make -j8 all"),
        ("make --jobs", "make --jobs=8"),
        ("make -kj", "make -kj8"),
        ("cmake --build out -j", "cmake --build out -j8"),
    ],
)
def test_an_unlimited_j_is_always_limited(command: str, out: str) -> None:
    argv, _ = plan(command.split(), {}, cpus=4).apply(8)
    assert " ".join(argv) == out


def test_unlimited_makeflags_are_always_limited() -> None:
    _, env = plan(["make", "all"], {"MAKEFLAGS": "-j"}, cpus=4).apply(8)
    assert env["MAKEFLAGS"] == "-j8"


@pytest.mark.parametrize(
    ("limit", "asked", "out"),
    [("2", 2, "vitest run"), ("8", 8, "vitest --maxWorkers=3 run")],
)
def test_vitest_is_never_raised_above_its_variable(limit: str, asked: int, out: str) -> None:
    found = plan(["vitest", "run"], {"VITEST_MAX_WORKERS": limit}, cpus=CPUS)
    argv, env = found.apply(3)
    assert found.workers == asked
    assert " ".join(argv) == out
    assert env["VITEST_MAX_WORKERS"] == str(min(int(limit), 3))
