"""Upgrade and uninstall smoke test, offline, with tiny made-up ``ballastd`` wheels."""

import base64
import hashlib
import shutil
import tempfile
import zipfile
from collections.abc import Mapping, Sequence
from pathlib import Path

import pytest
import smoke_upgrade_uninstall as smoke
from check_release_package import ToolError, run

needs_uv = pytest.mark.skipif(shutil.which("uv") is None, reason="uv is not on PATH")


def make_wheel(
    directory: Path,
    version: str,
    *,
    name: str = "ballastd",
    cli_version: str | None = None,
    exit_code: int = 0,
    extra_script: str | None = None,
) -> Path:
    scripts = ["ballast", "ballastd", *([extra_script] if extra_script else [])]
    info = f"{name}-{version}.dist-info"
    cli = (
        "import sys\n\n\n"
        "def main() -> None:\n"
        "    if '--version' in sys.argv:\n"
        f"        print('ballast {cli_version or version}')\n"
        "    else:\n"
        "        print('usage: ballast')\n"
        f"    raise SystemExit({exit_code})\n"
    )
    files = {
        f"{name}/__init__.py": f"__version__ = '{version}'\n",
        f"{name}/cli.py": cli,
        f"{info}/METADATA": f"Metadata-Version: 2.1\nName: {name}\nVersion: {version}\n",
        f"{info}/WHEEL": "Wheel-Version: 1.0\nRoot-Is-Purelib: true\nTag: py3-none-any\n",
        f"{info}/entry_points.txt": "[console_scripts]\n"
        + "".join(f"{script} = {name}.cli:main\n" for script in scripts),
    }
    record = [
        f"{path},sha256="
        f"{base64.urlsafe_b64encode(hashlib.sha256(text.encode()).digest()).decode().rstrip('=')},"
        f"{len(text.encode())}"
        for path, text in files.items()
    ]
    files[f"{info}/RECORD"] = "\n".join([*record, f"{info}/RECORD,,"]) + "\n"
    directory.mkdir(exist_ok=True)
    wheel = directory / f"{name}-{version}-py3-none-any.whl"
    with zipfile.ZipFile(wheel, "w") as archive:
        for path, text in files.items():
            archive.writestr(path, text.encode())
    return wheel


@pytest.fixture(autouse=True)
def scratch(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    directory = tmp_path / "scratch"
    directory.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(directory))
    return directory


@needs_uv
def test_upgrade_and_uninstall(
    tmp_path: Path, scratch: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    old = make_wheel(tmp_path / "old", "0.1.0", extra_script="ballast-guard")
    make_wheel(tmp_path / "new", "0.2.0")
    pattern = str(tmp_path / "new" / "*.whl")
    assert smoke.main(["--wheel", pattern, "--previous-wheel", str(old)]) == 0
    out = capsys.readouterr().out
    assert "upgrade and uninstall smoke ok: 0.1.0 -> 0.2.0; nothing left" in out
    assert "ballast-guard" in out
    assert "7. temporary directory removed" in out
    assert not list(scratch.iterdir())


@needs_uv
@pytest.mark.parametrize(
    ("kwargs", "message"),
    [
        ({"exit_code": 3}, "ballast --help failed"),
        ({"cli_version": "9.9.9"}, "ballast --version printed 'ballast 9.9.9'"),
    ],
)
def test_broken_command_fails(
    tmp_path: Path,
    scratch: Path,
    capsys: pytest.CaptureFixture[str],
    kwargs: Mapping[str, object],
    message: str,
) -> None:
    old = make_wheel(tmp_path / "old", "0.1.0")
    new = make_wheel(
        tmp_path / "new",
        "0.2.0",
        cli_version=str(kwargs["cli_version"]) if "cli_version" in kwargs else None,
        exit_code=3 if "exit_code" in kwargs else 0,
    )
    assert smoke.main(["--wheel", str(new), "--previous-wheel", str(old)]) == 1
    captured = capsys.readouterr()
    assert message in captured.err
    assert "smoke ok" not in captured.out
    assert not list(scratch.iterdir())


@pytest.mark.parametrize("previous", ["0.2.0", "0.3.0"])
@pytest.mark.parametrize("option", ["--previous-wheel", "--previous-version"])
def test_previous_must_be_older(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], previous: str, option: str
) -> None:
    new = make_wheel(tmp_path / "new", "0.2.0")
    value = previous
    if option == "--previous-wheel":
        value = str(make_wheel(tmp_path / "old", previous))
    assert smoke.main(["--wheel", str(new), option, value]) == 1
    assert "is not older than 0.2.0" in capsys.readouterr().err


@pytest.mark.parametrize("count", [0, 2])
def test_pattern_must_match_one_file(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], count: int
) -> None:
    for number in range(count):
        make_wheel(tmp_path / "dist", f"0.{number}.0")
    assert smoke.main(["--wheel", str(tmp_path / "dist" / "*.whl")]) == 2
    assert f"found {count}" in capsys.readouterr().err


def test_wrong_package_name(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    wheel = make_wheel(tmp_path, "0.2.0", name="other")
    assert smoke.main(["--wheel", str(wheel)]) == 2
    assert "Name is 'other'" in capsys.readouterr().err


@needs_uv
def test_unreachable_index_is_an_error(
    tmp_path: Path,
    scratch: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    installs: list[Sequence[str]] = []

    def offline(argv: Sequence[str], *, cwd: Path, env: Mapping[str, str] | None = None) -> str:
        if "install" in argv:
            installs.append(argv)
            raise ToolError("index unreachable")
        return run(argv, cwd=cwd, env=env)

    monkeypatch.setattr(smoke, "run", offline)
    new = make_wheel(tmp_path / "new", "0.2.0")
    assert smoke.main(["--wheel", str(new)]) == 2
    captured = capsys.readouterr()
    assert "index unreachable" in captured.err
    assert "smoke ok" not in captured.out
    assert installs[0][-1] == "ballastd<0.2.0"
    assert not list(scratch.iterdir())


def test_leftovers(tmp_path: Path) -> None:
    scripts, site = tmp_path / "Scripts", tmp_path / "site-packages"
    scripts.mkdir()
    (site / "ballastd").mkdir(parents=True)
    (site / "other").mkdir()
    for name in ("Ballast.exe", "ballast", "ballast-guard.exe", "extra.exe", "python.exe"):
        (scripts / name).touch()
    found = smoke.leftovers(scripts, [site], ["extra"])
    assert sorted(Path(p).name for p in found) == sorted(
        ["Ballast.exe", "ballast", "ballast-guard.exe", "extra.exe", "ballastd"]
    )


def test_versions_are_ordered() -> None:
    versions = ["0.6.3", "0.6.4.dev1", "0.6.4.dev2", "0.6.4", "0.10.0"]
    assert sorted(sorted(versions), key=smoke.parse_version) == versions


@pytest.mark.parametrize(
    "text", ["1.2.3; x", "--help", "0.6", "1.2.3rc1", "1.2.3\n", " 1.2.3", "1.2.3.dev", ""]
)
def test_version_rejected(text: str) -> None:
    with pytest.raises(smoke.SmokeError):
        smoke.parse_version(text)


def test_bad_previous_version_is_a_usage_error(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    wheel = make_wheel(tmp_path, "0.2.0")
    assert smoke.main(["--wheel", str(wheel), "--previous-version", "1.2.3; x"]) == 2
    assert "not a version" in capsys.readouterr().err


@pytest.mark.parametrize("pattern", ["", "."])
def test_empty_pattern_is_a_usage_error(pattern: str) -> None:
    assert smoke.main(["--wheel", pattern]) == 2
