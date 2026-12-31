"""Exercise the public gate in isolated repositories with synthetic fixtures."""

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
from check_hygiene import name_digest, scan_text

ROOT = Path(__file__).resolve().parents[1]
# A made-up name. It is in two parts so that the name check does not find it in this file.
CANARY = "zq7 can" + "ary orchid"


def _fixture_env(directory: Path) -> dict[str, str]:
    """The environment of a fixture repository: its own identity, no git setting of this host.

    A global ``core.hooksPath`` may lead to a privacy hook, which rightly refuses the findings
    that these tests commit on purpose."""
    config = directory / "gitconfig"
    config.write_text("", encoding="utf-8")
    env = {name: value for name, value in os.environ.items() if not name.startswith("GIT_")}
    env["GIT_CONFIG_GLOBAL"] = str(config)
    env["GIT_CONFIG_NOSYSTEM"] = "1"
    for role in ("AUTHOR", "COMMITTER"):
        env[f"GIT_{role}_NAME"] = "Fixture"
    env["GIT_AUTHOR_EMAIL"] = "fixture@users.noreply.github.com"
    env["GIT_COMMITTER_EMAIL"] = "noreply@github.com"
    return env


def _git(root: Path, env: dict[str, str], *args: str) -> str:
    executable = shutil.which("git")
    assert executable
    return subprocess.run(
        [executable, *args], cwd=root, env=env, capture_output=True, text=True, check=True
    ).stdout.strip()


@pytest.mark.parametrize("host", ["empty", "refusing hook"])
def test_fixture_commit_ignores_the_host(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, host: str
) -> None:
    hooks = tmp_path / "hooks"
    hooks.mkdir()
    hook = hooks / "pre-commit"
    hook.write_bytes(b"#!/bin/sh\necho refused by the host >&2\nexit 1\n")
    hook.chmod(0o755)
    config = tmp_path / "host.gitconfig"
    text = "" if host == "empty" else f'[core]\n\thooksPath = "{hooks.as_posix()}"\n'
    config.write_text(text, encoding="utf-8")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(config))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    for role in ("AUTHOR", "COMMITTER"):
        for part in ("NAME", "EMAIL"):
            monkeypatch.delenv(f"GIT_{role}_{part}", raising=False)
    env = _fixture_env(tmp_path)
    root = tmp_path / "repository"
    root.mkdir()
    _git(root, env, "init", "-q")
    if host == "refusing hook":
        exposed = {**env, "GIT_CONFIG_GLOBAL": str(config)}
        with pytest.raises(subprocess.CalledProcessError) as refused:
            _git(root, exposed, "commit", "--allow-empty", "-qm", "refused")
        assert "refused by the host" in refused.value.stderr
    _git(root, env, "commit", "--allow-empty", "-qm", "change")
    assert _git(root, env, "log", "--format=%an <%ae> %cn <%ce>") == (
        "Fixture <fixture@users.noreply.github.com> Fixture <noreply@github.com>"
    )


@pytest.mark.parametrize(
    ("rule", "value"),
    [
        ("author_email", "fixture@" + "gmail.com"),
        ("committer_email", "fixture@example.invalid"),
        ("gitlab_token", "gl" + "pat-" + "A" * 20),
        ("personal_home_path", "/" + "home" + "/fixture"),
        ("windows_user_path", "D:" + r"\\users\\fixture"),
        ("private_or_cgnat_ip", ".".join(("192", "168", "1", "2")) + "."),
        ("private_or_cgnat_ip", ".".join(("100", "64", "1", "2"))),
        ("private_or_cgnat_ip", ".".join(("169", "254", "1", "2"))),
        ("private_ipv6", "".join(("fe80", "::1"))),
        ("private_ipv6", "".join(("fd00", "::1"))),
        ("private_name", CANARY),
        ("apache_license", "unrelated licence"),
        ("apache_license", None),
        ("notice", "  \n"),
        ("notice", None),
        ("", "clean"),
    ],
)
def test_gate(
    tmp_path: Path, tmp_path_factory: pytest.TempPathFactory, rule: str, value: str | None
) -> None:
    private = tmp_path_factory.mktemp("private")
    env = _fixture_env(private)
    names = private / "names.sha256"
    digest = name_digest(CANARY, b"0" * 64)
    names.write_text(f"# privacy-scan names v2 hmac\n{digest}\n", encoding="utf-8")
    names.with_name("names.key").write_text("0" * 64, encoding="utf-8")
    env["PRIVACY_SCAN_NAMES"] = str(names)
    env["PRIVACY_SCAN_KEY_FILE"] = ""

    def git(*args: str) -> str:
        return _git(tmp_path, env, *args)

    script = tmp_path / "scripts" / "check_hygiene.py"
    script.parent.mkdir()
    shutil.copyfile(ROOT / "scripts" / script.name, script)
    git("init", "-q")
    for name in ("LICENSE", "NOTICE"):
        shutil.copyfile(ROOT / name, tmp_path / name)
    git("add", "LICENSE", "NOTICE")
    git("commit", "-qm", "base")
    base = git("rev-parse", "HEAD")
    if rule.endswith("_email"):
        assert value
        env["GIT_" + rule.upper()] = value
    else:
        filename = {"apache_license": "LICENSE", "notice": "NOTICE"}.get(rule, "sample")
        path = tmp_path / filename
        if value is None:
            path.unlink()
        else:
            path.write_text(value, encoding="utf-8")
        git("add", "-A", "--", filename)
    git("commit", "--allow-empty", "-qm", "change")
    change = git("rev-parse", "HEAD")
    env["GIT_AUTHOR_EMAIL"] = env["GIT_COMMITTER_EMAIL"] = "noreply@github.com"
    git("commit", "--allow-empty", "-qm", "clean tip")
    result = subprocess.run(
        [sys.executable, str(script), "--base", base],
        check=False,
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
    )
    print(result.returncode, result.stderr.strip() or result.stdout.strip())
    assert result.returncode == int(bool(rule))
    if rule:
        assert f"[{rule}]" in result.stderr
        assert "1 finding(s)" in result.stderr
        assert (change if rule.endswith("_email") else filename) in result.stderr


@pytest.mark.parametrize(
    ("sample", "expected"),
    [
        ("".join(("fe80", "::1")), ["private_ipv6"]),
        ("".join(("fe80", "::1: down")), ["private_ipv6"]),
        ("".join(("gateway:fe80", "::1")), ["private_ipv6"]),
        ("".join(("addr=fd00", "::1: x")), ["private_ipv6"]),
        ("".join(("fe80", "::1%eth0")), ["private_ipv6"]),
        ("".join(("fc00", "::")), ["private_ipv6"]),
        ("std::vector::x", []),
        ("12:30:45", []),
        ('"C:' + '\\\\Users\\\\"', []),
        ("C:" + "\\Users\\", []),
        ("C:" + r"\\Users\\{user}\\tool.exe", []),
        ("C:" + r"\Users\%USERNAME%\tool.exe", []),
        ("C:" + r"\Users\$env:USERNAME\tool.exe", []),
        ("C:" + r"\Users\`name`", []),
        ("C:" + r"\\Users\\fixture", ["windows_user_path"]),
        ("C:" + r"\Users\fixture", ["windows_user_path"]),
    ],
)
def test_address_and_path_boundaries(sample: str, expected: list[str]) -> None:
    assert [finding.rule for finding in scan_text(sample)] == expected


@pytest.mark.parametrize("separator", [" + ", " ", "\n    ", " +\n    "])
@pytest.mark.parametrize(
    ("parts", "rule"),
    [
        (("fd7a:", "115c:a1e0::/48"), "private_ipv6"),
        (("192.", "168.", "1.2"), "private_or_cgnat_ip"),
    ],
)
def test_split_ip(parts: tuple[str, ...], rule: str, separator: str) -> None:
    expression = separator.join(map(repr, parts))
    source = f"network = (\n    {expression}\n)"
    assert [(f.line, f.rule) for f in scan_text(source)] == [(2, rule)]


@pytest.mark.parametrize(
    "root", ["/mnt/d", r"\\server\share\folder", "//server/share", r"\\\\server\\share"]
)
def test_windows_mounts(root: str) -> None:
    separator = "\\" if root.startswith("\\") else "/"
    folder = separator.join((root, "Users", ""))
    assert not scan_text(f'"{folder}"')
    assert "windows_user_path" in {f.rule for f in scan_text(folder + "fixture")}
