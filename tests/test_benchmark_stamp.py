"""Benchmark claims name the commit they were measured on, or have a sidecar entry."""

from __future__ import annotations

import json
import shutil
from pathlib import Path

import check_benchmark_stamp as stamp
import check_hygiene
import pytest

REPO = Path(__file__).resolve().parent.parent
CLAIM = "## Speed\n\nThe median was 12 ms in this run.\n"
REPORT = "docs/benchmarks/run.md"
INDEX = "docs/benchmarks/README.md"
TABLE = "| Run | Report |\n| --- | --- |\n| first, 5 ms | [a](a.md) |\n"


@pytest.fixture(autouse=True)
def identity(tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch) -> None:
    config = tmp_path_factory.mktemp("git") / "config"
    config.write_text("", encoding="utf-8")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(config))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    for role in ("AUTHOR", "COMMITTER"):
        monkeypatch.setenv(f"GIT_{role}_NAME", "tester")
        monkeypatch.setenv(f"GIT_{role}_EMAIL", "noreply@github.com")


def write(root: Path, name: str, text: str) -> None:
    path = root / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(text.encode())


def commit(root: Path) -> str:
    check_hygiene._git(root, "add", "-A")
    check_hygiene._git(root, "commit", "--allow-empty", "-m", "change")
    return check_hygiene._git(root, "rev-parse", "HEAD").strip()


def repository(root: Path) -> str:
    """A new repository; returns a commit whose short name has a letter and a digit."""
    root.mkdir(exist_ok=True)
    check_hygiene._git(root, "init", "-q")
    while True:
        sha = commit(root)
        if stamp.SHA.fullmatch(sha[:7]):
            return sha[:7]


def entry(root: Path, file: str, anchor: str, **extra: str) -> dict[str, str]:
    claims = stamp.claims_of(file, (root / file).read_text(encoding="utf-8"))
    figures = next(claim.figures for claim in claims if claim.anchor == anchor)
    return {"file": file, "anchor": anchor, "figures": figures, **(extra or {"waiver": "old"})}


def sidecar(root: Path, *entries: dict[str, str]) -> None:
    write(root, stamp.SIDECAR, json.dumps({"version": 1, "entries": list(entries)}))


def run(root: Path, capsys: pytest.CaptureFixture[str]) -> tuple[int, str]:
    code = stamp.main(["--root", str(root)])
    captured = capsys.readouterr()
    assert (captured.out + captured.err).isascii()
    return code, captured.out + captured.err


@pytest.mark.parametrize("mark", ["{}", "`{}`"])
def test_a_stamped_claim_passes(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], mark: str
) -> None:
    sha = repository(tmp_path)
    write(tmp_path, "README.md", f"{CLAIM}Commit {mark.format(sha)}.\n")
    commit(tmp_path)
    code, out = run(tmp_path, capsys)
    assert (code, "1 claims: 1 stamped in text" in out) == (0, True)


def test_unstamped_fails_and_waived_passes(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    write(tmp_path, "README.md", CLAIM)
    code, out = run(tmp_path, capsys)
    assert code == 1
    assert "README.md:1: [unstamped_claim]" in out
    sidecar(tmp_path, entry(tmp_path, "README.md", "Speed"))
    assert run(tmp_path, capsys)[0] == 0
    write(tmp_path, "README.md", CLAIM + "\n## Speed\n\nThe median was 3 ms.\n")
    code, out = run(tmp_path, capsys)
    assert code == 1
    assert 'anchor "Speed#2"' in out


def test_reworded_prose_passes_and_a_changed_number_fails(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    write(tmp_path, "README.md", CLAIM)
    sidecar(tmp_path, entry(tmp_path, "README.md", "Speed"))
    write(tmp_path, "README.md", CLAIM.replace("in this run", "when we looked"))
    assert run(tmp_path, capsys)[0] == 0
    write(tmp_path, "README.md", CLAIM.replace("12 ms", "13 ms"))
    code, out = run(tmp_path, capsys)
    assert code == 1
    assert "[changed_figures]" in out
    assert entry(tmp_path, "README.md", "Speed")["figures"] in out


def figures(text: str) -> str:
    return stamp.digest(stamp.parse_lines(text))


def test_a_sign_is_part_of_the_figure() -> None:
    texts = [f"Throughput rose {sign}5% in the benchmark." for sign in ("", "+", "-", "\u2212")]
    assert len({figures(text) for text in texts}) == 4
    assert figures(texts[0]) == "ef2d127de37b942b"


@pytest.mark.parametrize("sign", ["-", "\u2212"])
def test_a_waiver_fails_after_a_sign_is_reversed(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], sign: str
) -> None:
    claim = "## Speed\n\nThroughput rose +5% in the benchmark.\n"
    write(tmp_path, "README.md", claim)
    sidecar(tmp_path, entry(tmp_path, "README.md", "Speed"))
    assert run(tmp_path, capsys)[0] == 0
    write(tmp_path, "README.md", claim.replace("+", sign))
    code, out = run(tmp_path, capsys)
    assert code == 1
    assert "[changed_figures]" in out


@pytest.mark.parametrize(
    "text",
    ["{}5%", "- {}5%", "({}5%)", "|{}5%|", "**{}5%**", "_{}5%_", "`{}5%`", "+1%/{}5%", "{}1,234.5"],
)
def test_where_a_sign_counts(text: str) -> None:
    assert len({figures(text.format(sign)) for sign in ("", "+", "-", "\u2212")}) == 4


@pytest.mark.parametrize(
    ("text", "plain"),
    [
        ("- 5 ms", "5 ms"),
        ("+ 5 ms", "5 ms"),
        ("- **5 ms**", "5 ms"),
        ("5-6 ms", "5 to 6 ms"),
        ("5\u22126 ms", "5 to 6 ms"),
        ("5 - 6 ms", "5 to 6 ms"),
        ("5%-6%", "5% to 6%"),
        ("5ms-6ms", "5 to 6 ms"),
        ("2\u00d7-3\u00d7", "2 to 3"),
        ("**5**-**6**", "5 to 6"),
        ("`5`-6", "5 to 6"),
        ("qwen-4", "qwen 4"),
        ("2026-12-24", "2026 12 24"),
    ],
)
def test_what_is_no_sign(text: str, plain: str) -> None:
    assert figures(text) == figures(plain)


def test_a_new_row_and_a_new_report_fail(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repository(tmp_path)
    write(tmp_path, INDEX, TABLE)
    commit(tmp_path)
    sidecar(tmp_path, entry(tmp_path, INDEX, "a.md"))
    assert run(tmp_path, capsys)[0] == 0
    write(tmp_path, INDEX, TABLE + "| second | [b](b.md) |\n| third | none |\n")
    code, out = run(tmp_path, capsys)
    assert code == 1
    assert 'anchor "b.md"' in out
    assert 'anchor "third | none"' in out
    write(tmp_path, INDEX, TABLE)
    write(tmp_path, REPORT, "# Run\n\nNothing yet.\n")
    check_hygiene._git(tmp_path, "add", "-A")
    code, out = run(tmp_path, capsys)
    assert code == 1
    assert f"{REPORT}:1: [unstamped_claim]" in out


def bare(table: str) -> str:
    return "".join(line.strip("| ") + "\n" for line in table.splitlines())


def test_an_index_table_without_outer_pipes_is_read(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    table = TABLE + "| second, 6 ms | [b](b.md) |\n| third | none |\n"
    found = [(claim.anchor, claim.figures) for claim in stamp.claims_of(INDEX, table)]
    assert [anchor for anchor, _ in found] == ["a.md", "b.md", "third | none"]
    assert [(c.anchor, c.figures) for c in stamp.claims_of(INDEX, bare(table))] == found
    write(tmp_path, INDEX, bare(table))
    code, out = run(tmp_path, capsys)
    assert (code, out.count("[unstamped_claim]")) == (1, 3)


@pytest.mark.parametrize(
    ("text", "anchors"),
    [
        (TABLE + "second | [b](b.md)\n| third | [c](c.md) |\n", ["a.md", "b.md", "c.md"]),
        ("Runs:\nRun | Report\n:-- | --:\none | [a](a.md)\n", ["a.md"]),
        ("a \\| b | Report\n--- | ---\none | [a](a.md)\n", ["a.md"]),
        (bare(TABLE) + "\nSee x | y.\n", ["a.md"]),
        ("Run | Report\nis how a | b reads.\n", []),
        ("Run | Report\n---\none | [a](a.md)\n", []),
        ("```\n" + bare(TABLE) + "```\n", []),
    ],
)
def test_what_is_a_row_of_the_index(text: str, anchors: list[str]) -> None:
    assert [claim.anchor for claim in stamp.claims_of(INDEX, text)] == anchors


def test_an_unknown_commit_needs_history_to_fail(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    origin = tmp_path / "origin"
    repository(origin)
    write(origin, "README.md", CLAIM + "Commit abc1234.\n")
    commit(origin)
    code, out = run(origin, capsys)
    assert code == 1
    assert "[unknown_commit] abc1234 does not resolve" in out
    check_hygiene._git(tmp_path, "clone", "-q", "--depth", "1", origin.as_uri(), "clone")
    code, out = run(tmp_path / "clone", capsys)
    assert code == 0
    assert "only the syntax" in out


def test_a_sidecar_commit_must_resolve(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    sha = repository(tmp_path)
    write(tmp_path, "README.md", CLAIM)
    commit(tmp_path)
    for name, expected in ((sha, 0), ("abc1234", 1)):
        sidecar(tmp_path, entry(tmp_path, "README.md", "Speed", commit=name, evidence="log"))
        assert run(tmp_path, capsys)[0] == expected


def test_a_folder_inside_a_repository_is_read_by_itself(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repository(tmp_path)
    inner = tmp_path / "inner"
    write(inner, "README.md", CLAIM)
    assert run(inner, capsys)[0] == 1


@pytest.mark.parametrize(
    "text",
    [
        CLAIM + "It used 2147483648 bytes.\n",
        CLAIM + "Word deadbeef.\n",
    ],
)
def test_numbers_and_words_are_no_commit(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], text: str
) -> None:
    write(tmp_path, "README.md", text)
    assert run(tmp_path, capsys)[0] == 1


@pytest.mark.parametrize(
    "text",
    [
        "## Example\n\n```sh\n# measured median 12 ms\n```\n",
        "## Settings\n\n| Name | Default |\n| --- | --- |\n| timeout | 30 s |\n",
        "## Settings\n\nName | Default\n--- | ---\ntimeout | 30 s\n",
        "## Option\n\nSet `measured` to 30 s.\n",
        "## Replay\n\nA model, not a measurement:\n\n"
        "| Run | Held |\n| --- | --- |\n| one | 30 s |\n",
    ],
)
def test_no_claim(text: str) -> None:
    assert stamp.claims_of("docs/x.md", text) == []


def test_a_fence_does_not_split_a_section_and_a_lead_in_counts() -> None:
    text = "## Speed\n\nWe measured this:\n\n- 12 ms\n\n~~~\n## not a heading\n~~~\n"
    assert [claim.anchor for claim in stamp.claims_of("docs/x.md", text)] == ["Speed"]


@pytest.mark.parametrize(
    "body",
    [
        "We measured this:\n\n- setup: idle\n- wait: 12 ms\n",
        "The measurements gave 12 ms.\n",
        "Run | Median\n--- | ---\none | 12 ms\n",
        "| Run | Median |\n| --- | --- |\none | 12 ms\n",
        "Run | Median\n--- | ---\n| one | 12 ms |\n",
        "We measured the start.\nRun | Time\n--- | ---\none | 12 ms\n",
        "The median of a | b\nwas 12 ms.\n",
        "Startup is measured at 12 ms.\n",
        "Latency dropped from 12 to 4 ms.\n",
        "Measured 2x faster than before.\n",
        "The median was 12 GB.\n",
        "Throughput was 41 tok/s.\n",
        "Median latency 12 ns.\n",
        "We measured 300 requests/s.\n",
        "The p95 was 1.2 h.\n",
        "```x``` is the mark.\n\n## Later\n\nThe median was 1 ms.\n",
    ],
)
def test_claim(body: str) -> None:
    assert stamp.claims_of("docs/x.md", "## Speed\n\n" + body)


def test_crlf_gives_the_same_digest() -> None:
    assert [c.figures for c in stamp.claims_of("README.md", CLAIM)] == [
        c.figures for c in stamp.claims_of("README.md", CLAIM.replace("\n", "\r\n"))
    ]


def test_a_stale_entry_is_a_note(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    write(tmp_path, "README.md", CLAIM)
    stale = {"file": "docs/gone.md", "anchor": "x", "figures": "0" * 16, "waiver": "old"}
    sidecar(tmp_path, entry(tmp_path, "README.md", "Speed"), stale)
    code, out = run(tmp_path, capsys)
    assert code == 0
    assert "note: entry matches no claim" in out


GOOD = {"file": "README.md", "anchor": "a", "figures": "0" * 16, "waiver": "w"}


@pytest.mark.parametrize(
    "content",
    [
        "not json",
        "[]",
        '{"version": 1}',
        '{"version": 2, "entries": []}',
        '{"version": true, "entries": []}',
        '{"version": 1.0, "entries": []}',
        '{"version": 1, "entries": {}}',
        '{"version": 1, "version": 1, "entries": []}',
        *(
            json.dumps({"version": 1, "entries": entries})
            for entries in (
                ["x"],
                [GOOD, GOOD],
                [{**GOOD, "more": "x"}],
                [{**GOOD, "waiver": ""}],
                [{**GOOD, "anchor": 1}],
                [{**GOOD, "figures": "0"}],
                [{**GOOD, "commit": "abc1234", "evidence": "e"}],
                [{key: value for key, value in GOOD.items() if key != "waiver"}],
                [{"file": "a", "anchor": "a", "figures": "0" * 16, "commit": "abc1234"}],
                [{"file": "a", "anchor": "a", "figures": "0" * 16, "commit": "x", "evidence": "e"}],
            )
        ),
    ],
)
def test_a_malformed_sidecar_is_an_error(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], content: str
) -> None:
    write(tmp_path, stamp.SIDECAR, content)
    assert run(tmp_path, capsys)[0] == 2


@pytest.mark.skipif(
    not (REPO / "docs" / "benchmarks").is_dir() or shutil.which("git") is None,
    reason="needs the documents and git",
)
def test_the_repository_passes(capsys: pytest.CaptureFixture[str]) -> None:
    code, out = run(REPO, capsys)
    assert code == 0, out


def test_a_checkout_that_git_cannot_read_is_an_error(tmp_path: Path) -> None:
    (tmp_path / ".git").write_text("gitdir: nowhere\n", encoding="utf-8")
    (tmp_path / "README.md").write_text("Nothing measured.\n", encoding="utf-8")
    assert stamp.main(["--root", str(tmp_path)]) == 2
