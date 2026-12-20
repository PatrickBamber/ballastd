"""Tests for the OSS hygiene scanner (scripts/check_hygiene.py)."""

from __future__ import annotations

import importlib.util
import sys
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


def test_detects_blocked_org_terms_via_hashed_windows_and_substrings() -> None:
    blocked = frozenset(
        {
            hygiene.hash_term("Example Corp"),
            hygiene.hash_term("Mega Widget Holdings"),
            hygiene.hash_term("xorgapps"),
        }
    )
    assert hygiene.BLOCKED_TERM_HASHES
    assert any(
        f.rule == "blocked_org_name"
        for f in hygiene.scan_text("see Example-Corp docs", blocked_hashes=blocked)
    )
    assert any(
        f.rule == "blocked_org_name"
        for f in hygiene.scan_text("owned by mega widget holdings", blocked_hashes=blocked)
    )
    assert any(
        f.rule == "blocked_org_name"
        for f in hygiene.scan_text(
            "repo=myxorgappsdemo", blocked_hashes=blocked, substring_lengths=(8,)
        )
    )
    assert hygiene.scan_text("clean ballastd documentation", blocked_hashes=blocked) == []


def test_repository_is_hygiene_clean() -> None:
    assert hygiene.scan_repo(_REPO_ROOT) == []
