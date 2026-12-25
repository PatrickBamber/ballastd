"""Checks of scripts/check_release_package.py on synthetic artifacts (no build, no network)."""

from __future__ import annotations

import importlib.util
import io
import re
import sys
import tarfile
import zipfile
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

from ballastd import __version__

ROOT = Path(__file__).resolve().parent.parent
SCRIPTS = ROOT / "scripts"
PACKAGE_FILES = ["ballastd/__init__.py", "ballastd/py.typed"]
TRACKED = [
    "LICENSE",
    "NOTICE",
    "README.md",
    "pyproject.toml",
    *(f"src/{name}" for name in PACKAGE_FILES),
]
INFO = f"ballastd-{__version__}.dist-info"


def _load_release() -> ModuleType:
    spec = importlib.util.spec_from_file_location(
        "check_release_package", SCRIPTS / "check_release_package.py"
    )
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.path.insert(0, str(SCRIPTS))
    try:
        spec.loader.exec_module(module)
    finally:
        sys.path.remove(str(SCRIPTS))
    return module


release = _load_release()
PROJECT: dict[str, Any] = release.read_project(ROOT)


def metadata(readme: str = "# ballastd\n\n[docs](https://example.com/docs)\n") -> bytes:
    lines = [
        "Metadata-Version: 2.4",
        f"Name: {PROJECT['name']}",
        f"Version: {PROJECT['version']}",
        f"Summary: {PROJECT['description']}",
        f"License-Expression: {PROJECT['license']}",
        *(f"License-File: {name}" for name in PROJECT["license-files"]),
        f"Keywords: {','.join(PROJECT['keywords'])}",
        *(f"Classifier: {name}" for name in PROJECT["classifiers"]),
        *(f"Project-URL: {name}, {url}" for name, url in PROJECT["urls"].items()),
        f"Requires-Python: {PROJECT['requires-python']}",
        "Description-Content-Type: text/markdown",
    ]
    return ("\n".join(lines) + "\n\n" + readme).encode()


def wheel_files() -> dict[str, bytes]:
    scripts = "".join(f"{name} = {target}\n" for name, target in PROJECT["scripts"].items())
    return {
        **dict.fromkeys(PACKAGE_FILES, b""),
        f"{INFO}/METADATA": metadata(),
        f"{INFO}/licenses/LICENSE": (ROOT / "LICENSE").read_bytes(),
        f"{INFO}/licenses/NOTICE": (ROOT / "NOTICE").read_bytes(),
        f"{INFO}/entry_points.txt": f"[console_scripts]\n{scripts}".encode(),
    }


def sdist_files() -> dict[str, bytes]:
    names = [*release.SDIST_REQUIRED, *(f"src/{name}" for name in PACKAGE_FILES)]
    return {**dict.fromkeys(names, b""), "PKG-INFO": metadata()}


def test_project_metadata_is_ready_for_an_index() -> None:
    assert PROJECT["version"] == __version__
    assert PROJECT["license"] == "Apache-2.0"
    assert PROJECT["license-files"] == ["LICENSE", "NOTICE"]
    assert not [c for c in PROJECT["classifiers"] if c.startswith("License ::")]
    assert PROJECT["readme"] == "README.md"
    assert {"Homepage", "Repository", "Documentation", "Changelog", "Issues"} == set(
        PROJECT["urls"]
    )
    readme = metadata((ROOT / "README.md").read_text("utf-8"))
    assert release.check_metadata(readme, PROJECT, "readme") == []


@pytest.mark.parametrize(
    ("project", "module"),
    [
        ('version = "1.0"', '__version__ = "1.0"'),
        ('dynamic = ["version", "readme"]', '__version__ = "1.0"'),
        ('dynamic = ["version"]', ""),
        ('dynamic = ["version"]', '__version__ = "1.0"\n__version__ = "1.1"'),
    ],
)
def test_the_version_has_one_source(tmp_path: Path, project: str, module: str) -> None:
    (tmp_path / "pyproject.toml").write_text(f"[project]\n{project}\n", "utf-8")
    source = tmp_path / release.VERSION_FILE
    source.parent.mkdir(parents=True)
    source.write_text(module, "utf-8")
    with pytest.raises(release.ToolError):
        release.read_project(tmp_path)


def test_complete_artifacts_pass() -> None:
    assert release.check_wheel(wheel_files(), PROJECT, PACKAGE_FILES) == []
    assert release.check_sdist(sdist_files(), PROJECT, TRACKED) == []


@pytest.mark.parametrize(
    "missing",
    [
        "ballastd/py.typed",
        "ballastd/__init__.py",
        f"{INFO}/METADATA",
        f"{INFO}/licenses/LICENSE",
        f"{INFO}/licenses/NOTICE",
        f"{INFO}/entry_points.txt",
    ],
)
def test_wheel_reports_a_missing_file(missing: str) -> None:
    files = wheel_files()
    del files[missing]
    assert release.check_wheel(files, PROJECT, PACKAGE_FILES)


@pytest.mark.parametrize(
    "missing", ["LICENSE", "NOTICE", "README.md", "PKG-INFO", "src/ballastd/py.typed"]
)
def test_sdist_reports_a_missing_file(missing: str) -> None:
    files = sdist_files()
    del files[missing]
    assert f"sdist: {missing} is missing" in release.check_sdist(files, PROJECT, TRACKED)


def test_sdist_rejects_an_untracked_file_whatever_it_holds() -> None:
    files = {**sdist_files(), "docs/local.toml": b'BALLASTD_MUTATE_TOKEN="placeholder"\n'}
    problems = release.check_sdist(files, PROJECT, TRACKED)
    assert problems == ["sdist: docs/local.toml is not tracked by git"]
    assert release.check_sdist(files, PROJECT, [*TRACKED, "docs/local.toml"]) == []


@pytest.mark.parametrize(
    "stray",
    [
        ".env",
        ".env.local",
        "conf/ballastd.env",
        ".pypirc",
        "keys/id_ed25519",
        "server.pem",
        "state/ballastd.db",
        "uv.lock",
        ".venv/pyvenv.cfg",
        "src/ballastd/__pycache__/cli.cpython-311.pyc",
        ".claude/settings.local.json",
        "../escape.py",
    ],
)
def test_stray_files_are_rejected(stray: str) -> None:
    assert release.check_files({stray: b""}, "sdist")


def test_ordinary_project_files_are_accepted() -> None:
    names = ("plugins/claude-code/.mcp.json", "src/ballastd/envfile.py", "tests/test_envfile.py")
    assert release.check_files(dict.fromkeys(names, b"text\n"), "sdist") == []


def test_secret_content_is_rejected_without_being_printed() -> None:
    secret = "gh" + "p_" + "A" * 36
    (problem,) = release.check_files({"notes.md": secret.encode()}, "wheel")
    assert "github_token" in problem
    assert secret not in problem


def test_unexpected_wheel_file_is_rejected() -> None:
    files = {**wheel_files(), "tests/test_api.py": b""}
    assert "wheel: unexpected file tests/test_api.py" in release.check_wheel(
        files, PROJECT, PACKAGE_FILES
    )


@pytest.mark.parametrize(
    ("old", "new"),
    [
        (f"Version: {__version__}", "Version: 9.9.9"),
        ("License-Expression: Apache-2.0", "License-Expression: BSD-3-Clause"),
        ("Keywords: ", "Keywords: extra,"),
        ("Description-Content-Type: text/markdown", "Description-Content-Type: text/plain"),
        (
            "Requires-Python: ",
            "Classifier: License :: OSI Approved :: Apache Software License\nX-Other: ",
        ),
    ],
)
def test_metadata_differences_are_reported(old: str, new: str) -> None:
    raw = metadata().decode()
    assert old in raw
    assert release.check_metadata(raw.replace(old, new).encode(), PROJECT, "wheel")


def test_relative_readme_links_are_reported() -> None:
    (problem,) = release.check_metadata(metadata("[a](docs/a.md) [b](#b)\n"), PROJECT, "wheel")
    assert "docs/a.md" in problem


def test_archives_are_read_back(tmp_path: Path) -> None:
    wheel = tmp_path / "ballastd-1-py3-none-any.whl"
    with zipfile.ZipFile(wheel, "w") as archive:
        archive.writestr("ballastd/py.typed", b"x")
    assert release.read_wheel(wheel) == {"ballastd/py.typed": b"x"}
    for name, expected in (("ballastd-1/LICENSE", {"LICENSE": b"x"}), ("other/LICENSE", None)):
        sdist = tmp_path / "ballastd-1.tar.gz"
        with tarfile.open(sdist, "w:gz") as archive_out:
            member = tarfile.TarInfo(name)
            member.size = 1
            archive_out.addfile(member, io.BytesIO(b"x"))
        if expected is None:
            with pytest.raises(release.ToolError):
                release.read_sdist(sdist)
        else:
            assert release.read_sdist(sdist) == expected


def test_a_non_empty_out_dir_is_refused(tmp_path: Path) -> None:
    (tmp_path / "old.whl").write_bytes(b"")
    assert release.main(["--out-dir", str(tmp_path)]) == 2
    assert (tmp_path / "old.whl").exists()


def test_a_release_needs_its_tag_and_the_way_to_install_it() -> None:
    ready = {"README.md": f"{release.PYPI_INSTALL}\n", "llms.txt": 'uv tool install "ballastd"'}
    assert release.check_tag("v1.2.3", "1.2.3", ready) == []
    for tag in ("1.2.3", "v1.2.4", "v1.2.3-rc", "v1.2.3\nv1.2.3", "$(id)"):
        assert len(release.check_tag(tag, "1.2.3", ready)) == 1


@pytest.mark.parametrize(
    "text",
    [
        "ballastd is not on\nPyPI yet",
        "ballastd isn't on PyPI",
        "not yet on PyPI",
        "**not** on PyPI",
        "not published on PyPI",
        "not available from PyPI yet",
        "not\n> on PyPI",
    ],
)
def test_a_release_does_not_deny_that_it_is_on_pypi(text: str) -> None:
    texts = {"README.md": release.PYPI_INSTALL, "llms.txt": f"{release.PYPI_INSTALL}\n{text}"}
    assert release.check_tag("v1", "1", texts) == ["llms.txt: says that ballastd is not on PyPI"]


def test_the_readme_promises_pypi_only_when_the_release_is_ready() -> None:
    """Between two releases, either it says that ballastd is not there, or it names the command."""
    readme = (ROOT / "README.md").read_text("utf-8")
    denied = release._NOT_ON_PYPI.search(readme) is not None
    assert denied is not (release.PYPI_INSTALL in readme)


def test_the_workflow_publishes_only_a_release_and_without_a_secret() -> None:
    """Read as text, as there is no YAML library among the dependencies."""
    path = ROOT / ".github" / "workflows" / "publish.yml"
    if not path.is_file():
        pytest.skip("not part of the sdist")
    text = path.read_text("utf-8")
    assert text.count("permissions:") == 2
    assert re.findall(r"[\w-]+: write\b", text) == ["id-token: write"]
    assert text.count("environment:") == 1
    assert "    needs: [build, check]\n" in text
    top, _, publish = text.partition("\n  publish:\n")
    assert "\non:\n  release:\n    types: [published]\n  workflow_dispatch:\n\n" in top
    assert "\npermissions:\n  contents: read\n" in top
    assert "id-token" not in top
    assert "    if: github.event_name == 'release'\n" in publish
    assert "      name: pypi\n" in publish
    assert "    permissions:\n      id-token: write\n\n" in publish
    assert "run:" not in publish
    assert not re.search(r"secrets\b|password|pull_request", text)
    for used in re.findall(r"uses: (\S+)", text):
        assert re.fullmatch(r"[\w.-]+/[\w.-]+@[0-9a-f]{40}", used), used
    for block in re.findall(r"run: (.*?)(?=\n\n|\n        env:|\Z)", text, re.DOTALL):
        assert "${{" not in block


def test_files_that_differ_from_the_repository_are_reported(tmp_path: Path) -> None:
    (tmp_path / "a.py").write_bytes(b"x = 1\n")
    files = {"a.py": b"x = 1\n", "PKG-INFO": b"made by the build"}
    assert release.check_bytes(files, tmp_path, "sdist") == []
    files["a.py"] += b"INJECTED = True\n"
    assert release.check_bytes(files, tmp_path, "sdist") == [
        "sdist: a.py differs from the repository"
    ]
