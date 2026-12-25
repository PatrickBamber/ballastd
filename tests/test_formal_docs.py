"""Prose that cites the TLA+ model must name its real actions and configurations."""

from __future__ import annotations

import re
from pathlib import Path

from ballastd.orchestrator import engine

ROOT = Path(__file__).resolve().parent.parent
FORMAL = ROOT / "formal"


def tla_actions() -> set[str]:
    """Actions reachable from ``Next`` (``Step`` is a wrapper, not an action)."""
    spec = (FORMAL / "BallastdLedger.tla").read_text()
    step = spec[spec.index("Step(i) ==") : spec.index("Crash ==")]
    nxt = spec[spec.index("Next ==") :].splitlines()[0]
    names = set(re.findall(r"\b([A-Z][A-Za-z]+)\(i", step)) | set(re.findall(r"\b([A-Z]\w+)", nxt))
    return names - {"Next", "Step", "Clients"}


def test_tla_actions_parse() -> None:
    assert tla_actions() == {
        "Admit", "BeginSwitch", "Verify", "Start", "FinishStart", "Close",
        "Crash", "Recover", "PressureChange",
        "Reserve", "Attribute", "HoldUse", "Unreserve", "LoadUse", "Ended", "CoolDown",
    }  # fmt: skip


def test_engine_docstring_names_every_action_and_nothing_else() -> None:
    doc = engine.__doc__ or ""
    table = doc[doc.index("Formal action") : doc.index("Concurrency model")]
    cited: set[str] = set()
    for line in table.splitlines():
        cell = line[:21]
        cited |= set(re.findall(r"``(\w+)``", cell))
    assert cited == tla_actions()


def test_formal_readme_lists_every_broken_config() -> None:
    readme = (FORMAL / "README.md").read_text()
    rows = set(re.findall(r"^\| (\w+) \| \w+ \|", readme, flags=re.MULTILINE))
    configs = {p.stem for p in (FORMAL / "broken").glob("*.cfg")}
    assert rows == configs
    for cfg in (FORMAL / "broken").glob("*.cfg"):
        assert f'CONSTANT Fault = "{cfg.stem}"' in cfg.read_text()
        fault = f'Fault = "{cfg.stem}"'
        assert fault in (FORMAL / "BallastdLedger.tla").read_text(), cfg.stem
    spec = (FORMAL / "BallastdLedger.tla").read_text()
    for check in re.findall(r"^- \*\*(\w+)\*\*", readme, flags=re.MULTILINE):
        assert f"{check} ==" in spec, check
