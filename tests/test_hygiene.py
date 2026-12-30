"""Tests for the OSS hygiene scanner (scripts/check_hygiene.py)."""

from __future__ import annotations

import importlib.util
import re
import sys
import unicodedata
from pathlib import Path
from types import ModuleType

import pytest

_REPO_ROOT = Path(__file__).resolve().parent.parent
_SCRIPT_PATH = _REPO_ROOT / "scripts" / "check_hygiene.py"


def _load_hygiene() -> ModuleType:
    spec = importlib.util.spec_from_file_location("check_hygiene", _SCRIPT_PATH)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules["check_hygiene"] = module
    spec.loader.exec_module(module)
    return module


hygiene = _load_hygiene()

# A made-up name. It is in two parts so that the name check does not find it in this file.
CANARY = "zq7 can" + "ary orchid"
KEY = b"0" * 64
NAMES = hygiene.PrivateNames(frozenset({hygiene.name_digest(CANARY, KEY)}), KEY)


@pytest.fixture
def names_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A private list with the made-up name, and one for another repository."""
    monkeypatch.delenv("PRIVACY_SCAN_KEY_FILE", raising=False)
    path = tmp_path / "names.sha256"
    other = hygiene.name_digest(CANARY[:7], KEY)
    path.write_text(
        f"# privacy-scan names v2 hmac\n{min(NAMES.digests)}\n{other}\tother,more\n",
        encoding="utf-8",
    )
    path.with_name("names.key").write_bytes(KEY + b"\n")
    monkeypatch.setenv("PRIVACY_SCAN_NAMES", str(path))
    return path


def test_allows_loopback_unspecified_and_rfc5737_docs_ips() -> None:
    sample = "\n".join(
        [
            "bind = '127.0.0.1:7433'",
            "reject = '0.0.0.0'",
            "doc_a = '192.0.2.10'",
            "doc_b = '198.51.100.4'",
            "doc_c = '203.0.113.7'",
            "version = '0.1.0.dev0'",
        ]
    )
    assert hygiene.scan_text(sample) == []


@pytest.mark.parametrize(
    ("text", "expected_rule"),
    [
        ("/" + "home" + "/alice/project", "personal_home_path"),
        ("/" + "Users" + "/bob/code", "personal_home_path"),
        ("C:" + "\\" + "Users" + "\\" + "alice\\code", "windows_user_path"),
        (".".join(("192", "168", "1", "25")), "private_or_cgnat_ip"),
        (".".join(("10", "0", "0", "5")), "private_or_cgnat_ip"),
        (".".join(("172", "16", "4", "8")), "private_or_cgnat_ip"),
        (".".join(("100", "68", "12", "34")), "private_or_cgnat_ip"),
        (".".join(("169", "254", "1", "2")), "private_or_cgnat_ip"),
        ("-----" + "BEGIN " + "OPENSSH PRIVATE KEY-----", "private_key_block"),
        ("gh" + "p_" + "A" * 36, "github_token"),
        ("AK" + "IA" + "0123456789ABCDEF", "aws_access_key"),
        ("sk" + "-" + "a1b2c3d4e5f6g7h8i9j0k1", "api_secret_key"),
        ("https://" + "alice" + ":" + "s3cr3t" + "@example.invalid/repo", "url_credentials"),
    ],
)
def test_detects_disallowed_patterns(text: str, expected_rule: str) -> None:
    findings = hygiene.scan_text(text)
    assert any(f.rule == expected_rule for f in findings), findings


@pytest.mark.parametrize(
    "text",
    [
        CANARY,
        CANARY.upper(),
        CANARY.replace(" ", "-"),
        CANARY.replace(" ", "_"),
        CANARY.replace(" ", ""),
        CANARY[::-1],
        CANARY.replace(" ", "")[::-1],
    ],
)
def test_finds_a_private_name(text: str) -> None:
    findings = hygiene.scan_text(f"a line\nsee {text}, here", names=NAMES)
    assert [(found.line, found.rule) for found in findings] == [(2, "private_name")]
    assert text not in findings[0].format()


def test_other_text_has_no_private_name() -> None:
    assert hygiene.scan_text("an orchid and a canary", names=NAMES) == []
    assert hygiene.scan_text(CANARY, names=hygiene.NO_NAMES) == []


def test_reads_the_private_list_of_the_computer(names_file: Path) -> None:
    assert hygiene.load_names() == NAMES
    assert len(hygiene.load_names(every_scope=True).digests) == 2
    assert [found.rule for found in hygiene.scan_text(CANARY)] == ["private_name"]


def test_without_a_private_list_only_the_name_check_is_skipped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("PRIVACY_SCAN_NAMES", str(tmp_path / "none"))
    note = tmp_path / "note.md"
    note.write_text(CANARY, encoding="utf-8")
    assert hygiene.main([str(note)]) == 0
    assert "name check skipped" in capsys.readouterr().err
    note.write_text("gh" + "p_" + "A" * 36, encoding="utf-8")
    assert hygiene.main([str(note)]) == 1
    assert "[github_token]" in capsys.readouterr().err


def test_finds_a_private_name_with_accents_in_every_form() -> None:
    accented = CANARY.replace("a", "\u00e4")
    names = hygiene.PrivateNames(frozenset({hygiene.name_digest(accented, KEY)}), KEY)
    for form in ("NFC", "NFD"):
        text = unicodedata.normalize(form, accented)
        assert len(hygiene.scan_text(f"{text}\n{text[::-1]}", names=names)) == 2, form


_HEADER = "# privacy-scan names v2 hmac\n"


@pytest.mark.parametrize(
    ("content", "reason"),
    [
        (b"", "unknown format"),
        (_HEADER.encode(), "is empty"),
        (_HEADER.encode() + b"0123\n", "not a hash"),
        (_HEADER.encode() + b"0" * 64 + b" ballastd\n", "not a hash"),
        (b"\xff\xfe", "cannot be read"),
    ],
)
def test_a_private_list_that_cannot_be_used_is_an_error(
    names_file: Path, capsys: pytest.CaptureFixture[str], content: bytes, reason: str
) -> None:
    names_file.write_bytes(content)
    assert hygiene.main([str(_SCRIPT_PATH)]) == 2
    assert reason in capsys.readouterr().err


def test_a_private_list_that_is_a_folder_or_has_no_key_is_an_error(
    names_file: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    names_file.with_name("names.key").unlink()
    assert hygiene.main([str(_SCRIPT_PATH)]) == 2
    assert "key file cannot be read" in capsys.readouterr().err
    monkeypatch.setenv("PRIVACY_SCAN_NAMES", str(names_file.parent))
    assert hygiene.main([str(_SCRIPT_PATH)]) == 2
    assert "name list cannot be read" in capsys.readouterr().err


def test_the_scope_of_an_entry_may_have_spaces(names_file: Path) -> None:
    names_file.write_text(f"{_HEADER}{min(NAMES.digests)}\tother, ballastd\n", encoding="utf-8")
    assert hygiene.load_names() == NAMES


@pytest.mark.parametrize("script", ["check_hygiene.py", "check_benchmarks.py"])
def test_the_scripts_hold_no_list_of_hashes(script: str) -> None:
    source = (_SCRIPT_PATH.parent / script).read_text(encoding="utf-8")
    licence = "cfc7749b96f63bd31c3c42b5c471bf756814053e847c10f3eb003417bc523d30"
    assert set(re.findall(r"\b[0-9a-fA-F]{64}\b", source)) <= {licence}


def test_repository_is_hygiene_clean() -> None:
    assert hygiene.scan_repo(_REPO_ROOT) == []
