"""Tests for ``scripts/check_hygiene.py --history`` on small synthetic repositories."""

from __future__ import annotations

import json
import stat
from pathlib import Path

import check_hygiene as hygiene
import pytest

_ROOT = Path(__file__).resolve().parent.parent
_NOREPLY = "fixture@users.noreply.github.com"
# A made-up name. It is in two parts so that the name check does not find it in this file.
_CANARY = "zq7 can" + "ary orchid"
_KEY = b"0" * 64
_NAMES = hygiene.PrivateNames(frozenset({hygiene.name_digest(_CANARY, _KEY)}), _KEY)


def _address() -> str:
    return "".join(("fd00", "::1"))


def _token() -> str:
    return "gh" + "p_" + "A" * 36


@pytest.fixture(autouse=True)
def _isolated_git(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    config = tmp_path / "gitconfig"
    config.write_text("", encoding="utf-8")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(config))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    names = tmp_path / "names.sha256"
    names.write_text(f"# privacy-scan names v2 hmac\n{min(_NAMES.digests)}\n", encoding="utf-8")
    names.with_name("names.key").write_bytes(_KEY)
    monkeypatch.setenv("PRIVACY_SCAN_NAMES", str(names))
    monkeypatch.delenv("PRIVACY_SCAN_KEY_FILE", raising=False)
    for role in ("AUTHOR", "COMMITTER"):
        monkeypatch.setenv(f"GIT_{role}_NAME", "Fixture")
        monkeypatch.setenv(f"GIT_{role}_EMAIL", _NOREPLY)


class Repo:
    def __init__(self, root: Path) -> None:
        self.root = root
        root.mkdir(exist_ok=True)
        self.git("init", "-q")

    def git(self, *args: str, stdin: bytes | None = None) -> str:
        return hygiene._git_bytes(self.root, *args, stdin=stdin).decode("utf-8").strip()

    def commit(self, files: dict[str, str | bytes | None], message: str = "change") -> str:
        for name, content in files.items():
            path = self.root / name
            if content is None:
                path.unlink()
                continue
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(content.encode() if isinstance(content, str) else content)
        self.git("add", "-A")
        self.git("commit", "-q", "--allow-empty", "-m", message)
        return self.git("rev-parse", "HEAD")

    def publish(self, branch: str = "main", revision: str = "HEAD") -> None:
        self.git("update-ref", f"refs/remotes/origin/{branch}", revision)

    def blob(self, content: str) -> str:
        return self.git("hash-object", "-w", "--stdin", stdin=content.encode())

    def tree(self, entries: dict[str, str]) -> str:
        rows = b"".join(
            f"100644 blob {blob}\t{name}".encode() + b"\0" for name, blob in entries.items()
        )
        return self.git("mktree", "-z", stdin=rows)


@pytest.fixture
def repo(tmp_path: Path) -> Repo:
    made = Repo(tmp_path / "repo")
    made.commit({"readme": "clean\n"}, "base")
    made.publish()
    return made


def _run(capsys: pytest.CaptureFixture[str], root: Path, *flags: str) -> tuple[int, str, str]:
    code = hygiene.main(["--history", "--root", str(root), *flags])
    out, err = capsys.readouterr()
    return code, out, err


def _baseline(repo: Repo, *entries: object, raw: str | None = None) -> None:
    path = repo.root / "scripts" / "hygiene_history_baseline.json"
    path.parent.mkdir(exist_ok=True)
    text = json.dumps({"version": 1, "entries": list(entries)}) if raw is None else raw
    path.write_text(text, encoding="utf-8")


def _entry(blob: str, rule: str = "private_ipv6", path: str = "note") -> dict[str, str]:
    return {"blob": blob, "rule": rule, "path": path, "reason": "synthetic"}


def test_clean_history_passes(repo: Repo, capsys: pytest.CaptureFixture[str]) -> None:
    code, out, err = _run(capsys, repo.root)
    assert (code, err) == (0, "")
    assert "history check ok: 0 findings across 1 commit(s) and 1 blob(s), 1 ref(s)" in out


def test_clone_with_origin_and_shallow_clone(
    repo: Repo, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo.commit({"readme": "second\n"})
    for name, depth in (("full", ()), ("shallow", ("--depth", "1"))):
        hygiene._git(tmp_path, "clone", "-q", *depth, repo.root.as_uri(), name)
    assert _run(capsys, tmp_path / "full")[0] == 0
    code, _, err = _run(capsys, tmp_path / "shallow")
    assert code == 2
    assert "shallow" in err
    code, out, err = _run(capsys, tmp_path / "shallow", "--allow-shallow")
    assert code == 0
    assert "partial" in err
    assert "1 commit(s)" in out


def test_deleted_secret_is_found_and_not_printed(
    repo: Repo, capsys: pytest.CaptureFixture[str]
) -> None:
    blob = repo.blob(_token() + "\n")
    repo.commit({"dir/leak.txt": _token() + "\n"})
    repo.commit({"dir/leak.txt": None})
    repo.publish()
    code, out, err = _run(capsys, repo.root)
    assert code == 1
    assert f"{blob} dir/leak.txt:1: [github_token]" in err
    assert _token() not in out + err


@pytest.mark.parametrize("published", [True, False])
def test_other_branch_and_head_are_scanned(
    repo: Repo, capsys: pytest.CaptureFixture[str], published: bool
) -> None:
    base = repo.git("rev-parse", "HEAD")
    repo.commit({"note": _address()})
    if published:
        repo.publish("feature")
        repo.git("reset", "-q", "--hard", base)
    code, _, err = _run(capsys, repo.root)
    assert code == 1
    assert "note:1: [private_ipv6]" in err


@pytest.mark.parametrize("role", ["author", "committer"])
def test_commit_email_must_be_noreply(
    repo: Repo,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    role: str,
) -> None:
    email = "somebody@" + "example.invalid"
    monkeypatch.setenv(f"GIT_{role.upper()}_EMAIL", email)
    commit = repo.commit({})
    code, out, err = _run(capsys, repo.root)
    assert code == 1
    assert f"commit {commit}:1: [{role}_email] expected GitHub noreply" in err
    assert email not in out + err


def test_commit_message_and_names(
    repo: Repo, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    mail = "somebody@" + "gmail.com"
    monkeypatch.setenv("GIT_AUTHOR_NAME", _address())
    commit = repo.commit({}, f"token {_token()}\n\nReported-by: {mail}.")
    code, out, err = _run(capsys, repo.root)
    assert code == 1
    for rule in ("private_ipv6", "github_token", "personal_email"):
        assert f"commit {commit}:" in err
        assert f"[{rule}]" in err
    for value in (mail, _token(), _address()):
        assert value not in out + err


def test_raw_data_by_path(repo: Repo, capsys: pytest.CaptureFixture[str]) -> None:
    repo.commit({"a.CSV": "x,y\n", "copy.txt": "x,y\n", "b.parquet": b"PAR1\0\0"})
    repo.commit({"a.CSV": None, "copy.txt": None, "b.parquet": None})
    code, out, err = _run(capsys, repo.root)
    assert code == 1
    assert err.count("[raw_data_file]") == 2
    assert "a.CSV:1: [raw_data_file]" in err
    assert "b.parquet:1: [raw_data_file]" in err
    assert "history check failed: 2 finding(s)" in err
    assert "history check ok" not in out


def test_private_name(repo: Repo) -> None:
    repo.commit({"note": f"{_CANARY.title()}\n"}, _CANARY.replace(" ", ""))
    report = hygiene.scan_history(repo.root, names=_NAMES)
    assert [finding.rule for finding in report.findings] == ["private_name"] * 2
    assert not hygiene.scan_history(repo.root, names=hygiene.NO_NAMES).findings


def test_content_of_an_evil_merge(repo: Repo, capsys: pytest.CaptureFixture[str]) -> None:
    base = repo.git("rev-parse", "HEAD")
    other = repo.commit({"other": "clean too\n"})
    tree = repo.tree({"merged": repo.blob(_address())})
    merge = repo.git("commit-tree", "-p", base, "-p", other, "-m", "merge", tree)
    repo.git("reset", "-q", "--soft", merge)
    code, _, err = _run(capsys, repo.root)
    assert code == 1
    assert "merged:1: [private_ipv6]" in err


def test_folded_literal_and_binary_content(repo: Repo, capsys: pytest.CaptureFixture[str]) -> None:
    folded = 'x = ("fd00:" ":1")\n'
    repo.commit({"a.py": folded, "b.bin": b"\0" + _address().encode()})
    code, _, err = _run(capsys, repo.root)
    assert code == 1
    assert err.count("[private_ipv6]") == 1
    assert "a.py:1:" in err


def test_no_origin_refs_fails_closed(repo: Repo, capsys: pytest.CaptureFixture[str]) -> None:
    repo.git("update-ref", "-d", "refs/remotes/origin/main")
    for flags in ((), ("--allow-shallow",)):
        code, _, err = _run(capsys, repo.root, *flags)
        assert code == 2
        assert "refs/remotes/origin/" in err


def test_not_a_repository(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    code, _, err = _run(capsys, tmp_path)
    assert code == 2
    assert err.startswith("hygiene check error: ")
    assert err.count("\n") == 1


def test_missing_object_fails_closed(repo: Repo, capsys: pytest.CaptureFixture[str]) -> None:
    blob = repo.git("rev-parse", "HEAD:readme")
    loose = repo.root / ".git" / "objects" / blob[:2] / blob[2:]
    loose.chmod(stat.S_IWRITE | stat.S_IREAD)
    loose.unlink()
    code, out, err = _run(capsys, repo.root)
    assert code == 2
    assert "history check ok" not in out
    assert "hygiene check error" in err


def test_baseline_suppresses_only_the_exact_blob_and_rule(
    repo: Repo, capsys: pytest.CaptureFixture[str]
) -> None:
    first = _address() + "\n"
    repo.commit({"note": first})
    _baseline(repo, _entry(repo.blob(first)))
    code, out, _ = _run(capsys, repo.root)
    assert code == 0
    assert "1 reviewed finding(s)" in out

    second = first + _token() + "\n"
    repo.commit({"note": second})
    code, _, err = _run(capsys, repo.root)
    assert code == 1
    assert repo.blob(second) in err
    assert repo.blob(first) not in err

    _baseline(repo, _entry(repo.blob(first)), _entry(repo.blob(second)))
    code, _, err = _run(capsys, repo.root)
    assert code == 1
    assert "[github_token]" in err
    assert "[private_ipv6]" not in err


def test_path_findings_are_never_suppressed(repo: Repo, capsys: pytest.CaptureFixture[str]) -> None:
    name = "-".join(("x", "gh" + "p_" + "B" * 36))
    blob = repo.blob(_address())
    repo.commit({name: _address()})
    _baseline(repo, _entry(blob, path=name))
    code, out, err = _run(capsys, repo.root)
    assert code == 1
    assert f"{blob} <path withheld>:1: [github_token] in the path name" in err
    assert name not in out + err


def test_stale_entry_is_noted(repo: Repo, capsys: pytest.CaptureFixture[str]) -> None:
    _baseline(repo, _entry("a" * 40))
    code, out, _ = _run(capsys, repo.root)
    assert code == 0
    assert f"suppresses nothing: {'a' * 40} note: [private_ipv6]" in out


_GOOD = _entry("a" * 40)


@pytest.mark.parametrize(
    "document",
    [
        "{",
        "[]",
        '{"version": 1}',
        '{"version": 2, "entries": []}',
        '{"version": true, "entries": []}',
        '{"version": 1, "entries": {}}',
        '{"version": 1, "entries": [], "more": 1}',
        '{"version": 1, "version": 1, "entries": []}',
        *(
            json.dumps({"version": 1, "entries": entries})
            for entries in (
                ["x"],
                [{key: value for key, value in _GOOD.items() if key != "reason"}],
                [_GOOD | {"more": "x"}],
                [_GOOD | {"blob": "a" * 39}],
                [_GOOD | {"blob": "A" * 40}],
                [_GOOD | {"path": ""}],
                [_GOOD | {"reason": " "}],
                [_GOOD | {"reason": 1}],
                [_GOOD, _GOOD],
                [_GOOD | {"rule": "github_token"}],
                [_GOOD | {"rule": "raw_data_file"}],
                [_GOOD | {"rule": "author_email"}],
            )
        ),
    ],
)
def test_malformed_baseline(repo: Repo, capsys: pytest.CaptureFixture[str], document: str) -> None:
    _baseline(repo, raw=document)
    code, _, err = _run(capsys, repo.root)
    assert code == 2
    assert "baseline" in err


def test_unusual_names_are_escaped(repo: Repo, capsys: pytest.CaptureFixture[str]) -> None:
    names = {
        " spaced name ": " spaced name ",
        "-dash": "-dash",
        "n\u00e9": "n\\xe9",
        "a\n::error::b": "a\\n:\\x3aerror:\\x3ab",
        "##[group]c": "#\\x23[group]c",
    }
    blobs = [repo.blob(f"{_address()}\n{number}\n") for number in range(len(names))]
    shared = repo.blob(_address())
    entries = dict(zip(names, blobs, strict=True)) | {"same-1": shared, "same-2": shared}
    repo.publish("names", repo.git("commit-tree", "-m", "names", repo.tree(entries)))
    code, _, err = _run(capsys, repo.root)
    assert code == 1
    for blob, shown in zip(blobs, names.values(), strict=True):
        assert f"{blob} {shown}:1: [private_ipv6]" in err
    assert f"{shared} same-1 (+1 more paths):1: [private_ipv6]" in err
    assert err.isascii()
    assert "::error" not in err
    assert err.count("\n") == 7


@pytest.mark.parametrize("secret", [False, True])
def test_gitlink_path_is_checked(
    repo: Repo, capsys: pytest.CaptureFixture[str], secret: bool
) -> None:
    name = "gh" + "p_" + "C" * 36 if secret else "module"
    row = f"160000 commit {'1' * 40}\t{name}".encode() + b"\0"
    tree = repo.git("mktree", "-z", stdin=row)
    repo.publish("link", repo.git("commit-tree", "-m", "link", tree))
    code, out, err = _run(capsys, repo.root)
    assert code == int(secret)
    if secret:
        assert f"{'1' * 40} <path withheld>:1: [github_token] in the path name" in err
        assert name not in out + err


@pytest.mark.parametrize(
    "arguments",
    [["--history", "file"], ["--history", "--base", "HEAD"], ["--allow-shallow"]],
)
def test_incompatible_flags(arguments: list[str]) -> None:
    with pytest.raises(SystemExit) as stopped:
        hygiene.main(arguments)
    assert stopped.value.code == 2


def test_committed_baseline() -> None:
    baseline = hygiene.load_baseline(_ROOT / "scripts" / "hygiene_history_baseline.json")
    assert len(baseline) == 23


@pytest.mark.parametrize("encoding", ["utf-16", "utf-16-le", "utf-16-be"])
def test_secret_in_text_with_nul_bytes(
    repo: Repo, capsys: pytest.CaptureFixture[str], encoding: str
) -> None:
    repo.commit({"leak.txt": f"key {_token()}\n".encode(encoding)})
    code, out, err = _run(capsys, repo.root)
    assert code == 1
    assert "leak.txt:1: [github_token]" in err
    assert _token() not in out + err


def test_unknown_commit_header_is_scanned(repo: Repo, capsys: pytest.CaptureFixture[str]) -> None:
    raw = hygiene._git_bytes(repo.root, "cat-file", "commit", "HEAD")
    changed = raw.replace(b"\n\n", f"\nnote {_token()}\n\n".encode(), 1)
    made = repo.git("hash-object", "-t", "commit", "-w", "--stdin", "--literally", stdin=changed)
    repo.publish("odd", made)
    code, out, err = _run(capsys, repo.root)
    assert code == 1
    assert f"commit {made}:" in err
    assert _token() not in out + err


def test_private_name_in_a_noreply_address(repo: Repo, monkeypatch: pytest.MonkeyPatch) -> None:
    address = _CANARY.replace(" ", "") + "@users.noreply.github.com"
    monkeypatch.setenv("GIT_AUTHOR_EMAIL", address)
    repo.commit({})
    report = hygiene.scan_history(repo.root, names=_NAMES)
    assert [found.rule for found in report.findings] == ["private_name"]


def test_grafts_fail_closed(repo: Repo, capsys: pytest.CaptureFixture[str]) -> None:
    head = repo.git("rev-parse", "HEAD")
    (repo.root / ".git" / "info").mkdir(exist_ok=True)
    (repo.root / ".git" / "info" / "grafts").write_text(head + "\n", encoding="utf-8")
    code, _, err = _run(capsys, repo.root)
    assert code == 2
    assert "grafts" in err


def test_source_too_complex_to_parse_is_no_crash() -> None:
    assert hygiene.scan_text("a = '1.2'\n" + "-" * 200_000 + "1\n") == []
