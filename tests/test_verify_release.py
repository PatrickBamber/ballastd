"""The release verification driver with a made-up runner, and its two wrappers."""

import contextlib
import os
import shutil
import sys
import tempfile
import threading
from collections.abc import Mapping, Sequence
from pathlib import Path

import pytest
import verify_release
from verify_release import Completed

SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"
WORKFLOW = "permissions:\n  contents: read\njobs:\n  a:\n    steps: [{run: x}]\n"
PROGRAMS = (
    "ruff check",
    "ruff format",
    "mypy",
    "hygiene",
    "stamps",
    "log",
    "docs",
    "package",
    "smoke",
    "suite",
)
NUMBERS = {
    "ruff check": 1,
    "ruff format": 2,
    "mypy": 3,
    "hygiene": 4,
    "stamps": 5,
    "log": 6,
    "docs": 8,
    "package": 9,
    "smoke": 10,
    "history": 11,
    "suite": 11,
}
MARKS = (
    ("check_hygiene.py --history", "history"),
    ("-m ruff check", "ruff check"),
    ("-m ruff format", "ruff format"),
    ("-m mypy", "mypy"),
    ("check_hygiene.py", "hygiene"),
    ("check_benchmark_stamp.py", "stamps"),
    ("check_benchmarks.py", "log"),
    ("no:cacheprovider", "docs"),
    ("check_release_package.py", "package"),
    ("smoke_upgrade_uninstall.py", "smoke"),
    ("--dist loadfile", "suite"),
)


class FakeRunner:
    """Stands for all programs. The package check leaves a wheel where it is told to."""

    def __init__(self, fail: str = "", code: int = 1, raises: str = "", wheels: int = 1) -> None:
        self.fail = fail
        self.code = code
        self.raises = raises
        self.wheels = wheels
        self.lock = threading.Lock()
        self.calls: list[tuple[str, list[str], Mapping[str, str] | None]] = []
        self.built: list[Path] = []
        self.wheel_was_there = False
        self.finished: list[str] = []
        self.finished_before_suite: list[str] = []

    def __call__(
        self, argv: Sequence[str], cwd: Path, env: Mapping[str, str] | None = None
    ) -> Completed:
        line = " ".join(argv)
        step = next(name for mark, name in MARKS if mark in line)
        with self.lock:
            self.calls.append((step, list(argv), env))
        if step == "package":
            dist = Path(argv[-1])
            dist.mkdir()
            (dist / ".gitignore").write_text("*", encoding="utf-8")
            for number in range(self.wheels):
                wheel = dist / f"ballastd-{number}-py3-none-any.whl"
                wheel.write_bytes(b"x")
                self.built.append(wheel)
        if step == "smoke":
            self.wheel_was_there = Path(argv[-1]).is_file()
        with self.lock:
            if step == "suite":
                self.finished_before_suite = list(self.finished)
            self.finished.append(step)
        if step == self.raises:
            raise RuntimeError("boom")
        output = "== 3 passed in 1.00s ==\n"
        return Completed(self.code if step == self.fail else 0, output)

    def steps(self) -> list[str]:
        return [step for step, _, _ in self.calls]


@pytest.fixture
def root(tmp_path: Path) -> Path:
    folder = tmp_path / "checkout" / ".github" / "workflows"
    folder.mkdir(parents=True)
    (folder / "ci.yml").write_text(WORKFLOW, encoding="utf-8")
    return tmp_path / "checkout"


@pytest.fixture
def scratch(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    folder = tmp_path / "temporary"
    folder.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(folder))
    return folder


def summary(output: str) -> list[str]:
    lines = output.split("== summary ==")[1].splitlines()
    return [line for line in lines if line.startswith(("PASS ", "FAIL "))]


def failed(output: str) -> list[int]:
    return [int(line.split()[1]) for line in summary(output) if line.startswith("FAIL")]


def test_everything_passes(root: Path, scratch: Path, capsys: pytest.CaptureFixture[str]) -> None:
    runner = FakeRunner()
    assert verify_release.main([], root, runner) == 0
    output = capsys.readouterr().out
    assert [int(line.split()[1]) for line in summary(output)] == list(range(1, 12))
    assert failed(output) == []
    assert "--strict-history" in output
    assert "3 passed in 1.00s" in output
    assert output.rstrip().endswith("Overall: PASS")
    assert sorted(runner.steps()) == sorted(PROGRAMS)
    assert list(scratch.iterdir()) == []


@pytest.mark.parametrize("step", PROGRAMS)
def test_one_failure_fails_the_run_and_stops_nothing(
    step: str, root: Path, scratch: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    runner = FakeRunner(fail=step)
    assert verify_release.main([], root, runner) == 1
    output = capsys.readouterr().out
    assert failed(output) == [NUMBERS[step]]
    assert "Overall: FAIL (1 of 11 steps failed)" in output
    assert sorted(runner.steps()) == sorted(PROGRAMS)
    assert list(scratch.iterdir()) == []


def test_a_loose_workflow_fails_its_step(
    root: Path, scratch: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (root / ".github" / "workflows" / "bad.yml").write_text("a: b\n", encoding="utf-8")
    runner = FakeRunner()
    assert verify_release.main([], root, runner) == 1
    assert failed(capsys.readouterr().out) == [7]
    assert len(runner.calls) == len(PROGRAMS)
    assert list(scratch.iterdir()) == []


@pytest.mark.parametrize("wheels", [0, 2])
def test_without_exactly_one_wheel_the_upgrade_fails(
    wheels: int, root: Path, scratch: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    runner = FakeRunner(wheels=wheels)
    assert verify_release.main([], root, runner) == 1
    output = capsys.readouterr().out
    assert failed(output) == [10]
    assert f"found {wheels}" in output
    assert "smoke" not in runner.steps()
    assert list(scratch.iterdir()) == []


def test_the_upgrade_gets_the_wheel_that_was_built(root: Path, scratch: Path) -> None:
    runner = FakeRunner()
    assert verify_release.main([], root, runner) == 0
    argv = next(argv for step, argv, _ in runner.calls if step == "smoke")
    assert argv[-2:] == ["--wheel", str(runner.built[0])]
    assert runner.wheel_was_there
    assert runner.built[0].is_relative_to(scratch.resolve())
    assert not runner.built[0].exists()


def test_a_program_that_cannot_start_fails(
    root: Path, scratch: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert verify_release.main([], root, FakeRunner(fail="mypy", code=127)) == 1
    assert failed(capsys.readouterr().out) == [3]


@pytest.mark.parametrize("step", ["ruff check", "package", "smoke", "suite"])
def test_a_step_that_raises_fails_alone(
    step: str, root: Path, scratch: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    runner = FakeRunner(raises=step)
    assert verify_release.main([], root, runner) == 1
    output = capsys.readouterr().out
    assert failed(output) == [NUMBERS[step]]
    assert "RuntimeError: boom" in output
    assert sorted(runner.steps()) == sorted(PROGRAMS)
    assert list(scratch.iterdir()) == []


class KeptDirectory(contextlib.nullcontext[str]):
    """A temporary folder that is not removed."""

    def __init__(self, **_: object) -> None:
        super().__init__(tempfile.mkdtemp())


def test_a_temporary_folder_that_stays_fails_the_run(
    root: Path, scratch: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(tempfile, "TemporaryDirectory", KeptDirectory)
    assert verify_release.main([], root, FakeRunner()) == 1
    output = capsys.readouterr().out
    assert failed(output) == [9]
    assert "still there" in output


@pytest.mark.parametrize("fail", ["", "history"])
def test_strict_history_adds_a_step_that_counts(
    fail: str, root: Path, scratch: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    runner = FakeRunner(fail=fail)
    assert verify_release.main(["--strict-history"], root, runner) == bool(fail)
    output = capsys.readouterr().out
    assert len(summary(output)) == 12
    assert failed(output) == ([11] if fail else [])
    assert "History check not run" not in output
    assert "history" in runner.steps()


@pytest.mark.parametrize("argument", ["--nope", "--strict", "extra"])
def test_bad_arguments_run_nothing(argument: str, root: Path) -> None:
    runner = FakeRunner()
    with pytest.raises(SystemExit) as stopped:
        verify_release.main([argument], root, runner)
    assert stopped.value.code == 2
    assert runner.calls == []


def test_the_full_suite_runs_last_and_whole(
    root: Path, scratch: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PYTEST_ADDOPTS", "-k nothing")
    runner = FakeRunner()
    assert verify_release.main(["--strict-history"], root, runner) == 0
    assert sorted(runner.finished_before_suite) == sorted({*PROGRAMS, "history"} - {"suite"})
    step, argv, env = runner.calls[-1]
    assert step == "suite"
    assert argv == [sys.executable, "-m", "pytest", "-q", "-n", "4", "--dist", "loadfile"]
    assert env is not None
    assert "PYTEST_ADDOPTS" not in env
    docs = next(env for name, _, env in runner.calls if name == "docs")
    assert docs is not None
    assert "PYTEST_ADDOPTS" not in docs


@pytest.mark.parametrize(
    ("output", "ok"),
    [
        ("", False),
        ("== 5 skipped in 0.10s ==\n", False),
        ("0 passed, 5 skipped in 0.10s\n", False),
        ("2 deselected in 0.10s\n", False),
        ("2 subtests passed in 0.10s\n", False),
        ("diagnostic: 1 passed in 0.1s\n", False),
        ("diagnostic: 1 passed in 0.1s\nno tests ran in 0.01s\n", False),
        ("3 passed in 1.00s\n== no tests ran in 0.01s ==\n", False),
        ("3 passed in 1.00s\n2 xfailed in 0.10s\n", False),
        ("3 passed in 1.00s\n2 xpassed in 0.10s\n", False),
        ("3 passed in 1.00s\nsomething else\n", False),
        ("1 failed, 1 passed in 1.00s\n", False),
        ("1 passed, 1 error in 1.00s\n", False),
        ("1 passed, 1 errors in 1.00s\n", False),
        ("== 1 failed, 12 passed, 3 skipped, 2 errors in 1.00s ==\n", False),
        ("1 subtests failed, 1 passed in 1.00s\n", False),
        ("1 failed, 1 passed in 1.00s\n3 passed in 1.00s\n", True),
        ("1 passed, 5 skipped in 0.10s\n", True),
        ("4 passed, 2 skipped, 1 xfailed in 3.21s\n\n", True),
        ("== 4 passed, 1 deselected, 1 xpassed, 2 warnings in 1.00s ==\n", True),
        ("4 passed, 1 warning, 2 subtests passed in 1.00s\n", True),
        ("2 xfailed in 0.10s\n1700 passed, 90 skipped in 372.55s (0:06:12)\n", True),
    ],
)
def test_a_pytest_step_needs_a_test_that_passed(output: str, ok: bool, tmp_path: Path) -> None:
    def run(argv: Sequence[str], cwd: Path, env: Mapping[str, str] | None = None) -> Completed:
        return Completed(0, output)

    (result,) = verify_release.pytest_step(tmp_path, run, [])
    assert result.ok is ok
    assert result.detail.endswith((output.strip().splitlines() or ["no summary"])[-1].strip("= "))


def test_a_pytest_step_needs_exit_code_0(tmp_path: Path) -> None:
    def run(argv: Sequence[str], cwd: Path, env: Mapping[str, str] | None = None) -> Completed:
        return Completed(1, "3 passed, 1 error in 1.00s\n")

    (result,) = verify_release.pytest_step(tmp_path, run, [])
    assert not result.ok
    assert result.detail == "exit code 1: 3 passed, 1 error in 1.00s"


def test_the_drift_tests_exist() -> None:
    for node in verify_release.DOC_TESTS:
        path, _, name = node.partition("::")
        text = (SCRIPTS.parent / path).read_text(encoding="utf-8")
        assert not name or f"def {name}(" in text


def test_execute_gives_the_exit_code_and_both_outputs(tmp_path: Path) -> None:
    code = "import sys; print('out'); print('err', file=sys.stderr); sys.exit(3)"
    done = verify_release.execute([sys.executable, "-c", code], tmp_path)
    assert done.code == 3
    assert sorted(done.output.split()) == ["err", "out"]


def test_execute_reports_a_missing_program(tmp_path: Path) -> None:
    done = verify_release.execute([str(tmp_path / "no-such-program")], tmp_path)
    assert done.code == 127
    assert "could not start" in done.output


@pytest.mark.parametrize("name", ["verify-release.sh", "verify-release.ps1"])
def test_a_wrapper_names_the_driver(name: str) -> None:
    text = (SCRIPTS / name).read_text(encoding="utf-8")
    assert "scripts/verify_release.py" in text
    assert "--extra dev --extra tray --extra links" in text
    assert "exit 127" in text
    assert text.isascii()


def shell_command(name: str) -> list[str]:
    """How to start a wrapper here, or skip the test."""
    path = str(SCRIPTS / name)
    if name.endswith(".sh"):
        bash = shutil.which("bash")
        if os.name == "nt" or bash is None:
            pytest.skip("needs a real bash")
        return [bash, path]
    shell = shutil.which("pwsh") or shutil.which("powershell")
    if shell is None:
        pytest.skip("needs PowerShell")
    return [shell, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", path]


def test_the_bash_wrapper_parses() -> None:
    command = shell_command("verify-release.sh")
    assert (SCRIPTS / "verify-release.sh").read_text(encoding="utf-8").startswith("#!")
    done = verify_release.execute([command[0], "-n", command[1]], SCRIPTS)
    assert done.code == 0, done.output


@pytest.mark.parametrize("name", ["verify-release.sh", "verify-release.ps1"])
def test_a_wrapper_without_uv_exits_127(name: str, tmp_path: Path) -> None:
    command = shell_command(name)
    env = {**os.environ, "PATH": str(tmp_path)}
    done = verify_release.execute(command, tmp_path, env)
    assert done.code == 127, done.output
    assert "uv is not installed" in done.output


def with_fake_uv(folder: Path, code: int) -> dict[str, str]:
    """An environment whose ``uv`` prints its arguments and ends with ``code``."""
    if os.name == "nt":
        text = f"@echo off\necho %*\nexit /b {code}\n"
        (folder / "uv.cmd").write_text(text, encoding="ascii")
    else:
        fake = folder / "uv"
        fake.write_text(f'#!/bin/sh\necho "$@"\nexit {code}\n', encoding="ascii")
        fake.chmod(0o700)
    return first_on_path(folder)


def first_on_path(folder: Path) -> dict[str, str]:
    path = os.pathsep.join([str(folder), os.environ.get("PATH", "")])
    return {**os.environ, "PATH": path}


@pytest.mark.parametrize("code", [0, 2, 5])
@pytest.mark.parametrize("name", ["verify-release.sh", "verify-release.ps1"])
def test_a_wrapper_passes_arguments_and_the_exit_code(name: str, code: int, tmp_path: Path) -> None:
    command = shell_command(name)
    env = with_fake_uv(tmp_path, code)
    done = verify_release.execute([*command, "--strict-history"], tmp_path, env)
    assert done.code == code, done.output
    assert "scripts/verify_release.py --strict-history" in done.output


def from_a_session(before: str) -> list[str]:
    """Call the PowerShell wrapper from a session where the last program ended with 0."""
    *shell, _, path = shell_command("verify-release.ps1")
    script = f"$global:LASTEXITCODE = 0; {before}; & '{path}'; exit $LASTEXITCODE"
    return [*shell, "-Command", script]


def test_a_function_called_uv_does_not_stand_in_for_the_program(tmp_path: Path) -> None:
    command = from_a_session("function global:uv { }")
    done = verify_release.execute(command, tmp_path, with_fake_uv(tmp_path, 5))
    assert done.code == 5, done.output


@pytest.mark.skipif(os.name != "nt", reason="a broken program of Windows")
def test_a_uv_that_cannot_start_fails_whatever_ran_before(tmp_path: Path) -> None:
    (tmp_path / "uv.exe").write_text("not a program", encoding="ascii")
    done = verify_release.execute(from_a_session("$null"), tmp_path, first_on_path(tmp_path))
    assert done.code == 1, done.output
    assert "uv could not be run" in done.output
