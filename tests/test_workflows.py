"""The workflow files of this repository, and the parser and rules that check them."""

from pathlib import Path

import pytest
import verify_release
from verify_release import Node, Scalar, YamlError, parse_yaml, workflow_problems

REPOSITORY = Path(__file__).resolve().parent.parent
WORKFLOWS = sorted((REPOSITORY / ".github" / "workflows").glob("*.y*ml"))
SHA = "0123456789abcdef0123456789abcdef01234567"
NEEDS_CHECKOUT = pytest.mark.skipif(
    not (REPOSITORY / ".github").is_dir(), reason="the sdist has no workflows"
)
HEAD = "permissions:\n  contents: read\njobs:\n  a:\n"


def scalar(text: str, line: int, plain: bool = True, comment: str = "") -> Scalar:
    return Scalar(text, line, plain, comment)


def with_step(step: str) -> str:
    return f"{HEAD}    steps:\n      {step}\n"


@NEEDS_CHECKOUT
def test_there_are_workflows() -> None:
    assert {"ci.yml", "publish.yml", "oss-safety.yml"} <= {path.name for path in WORKFLOWS}


@pytest.mark.parametrize("path", WORKFLOWS, ids=lambda path: path.name)
def test_a_real_workflow_has_no_problems(path: Path) -> None:
    problems, _ = workflow_problems(path.name, path.read_text(encoding="utf-8"))
    assert problems == []


@NEEDS_CHECKOUT
def test_all_workflows_together_have_no_problems() -> None:
    assert verify_release.check_workflows(REPOSITORY)[0] == []


@NEEDS_CHECKOUT
def test_only_the_publish_job_may_write_an_id_token() -> None:
    text = (REPOSITORY / ".github" / "workflows" / "publish.yml").read_text(encoding="utf-8")
    tree = parse_yaml(text)
    assert isinstance(tree, dict)
    jobs = tree["jobs"]
    assert isinstance(jobs, dict)
    writers = []
    for name, job in jobs.items():
        assert isinstance(job, dict)
        permissions = job.get("permissions", {})
        assert isinstance(permissions, dict)
        if "id-token" in permissions:
            writers.append(name)
    assert writers == ["publish"]
    assert workflow_problems("other.yml", text)[0]


def test_a_folder_without_workflows_is_a_problem(tmp_path: Path) -> None:
    assert verify_release.check_workflows(tmp_path)[0]


def test_both_endings_are_read_and_bad_bytes_are_a_problem(tmp_path: Path) -> None:
    folder = tmp_path / ".github" / "workflows"
    folder.mkdir(parents=True)
    (folder / "a.yaml").write_text(with_step("- uses: a/b@main"), encoding="utf-8")
    (folder / "b.yml").write_bytes(b"\xff\n")
    problems, _ = verify_release.check_workflows(tmp_path)
    assert [line.split(":")[0] for line in problems] == ["a.yaml", "b.yml"]


@pytest.mark.parametrize(
    "step",
    [
        "- uses: actions/checkout@v6 # v6.1.0",
        "- uses: actions/checkout@main",
        f"- uses: actions/checkout@{SHA[:7]}",
        f"- uses: actions/checkout@{SHA.upper()}",
        "- uses: docker://alpine:3.20",
        "- uses: ${{ matrix.action }}",
        "- uses: actions/checkout",
        "- uses:",
        "- uses: [a/b@main]",
        "- uses: {x: y}",
        "- {uses: a/b@main}",
        f"- {{name: x, 'uses': \"a/b@main\"}} # {SHA}",
        '- "uses": "a/b@main"',
        "- 'uses': a/b@main",
        '- "\\u0075ses": a/b@main',
        '- {"uses":a/b@main}',
        "- {\n          uses:\n            a/b@main,\n        }",
        "- [{uses: a/b@main}]",
        "- - uses: a/b@main",
        "-\n        uses: a/b@main",
        "- run: |\n        uses: a/b@main",
        f"- uses: a/b/../c@{SHA}",
        "- uses: ./../action",
        "- uses: ./a b",
        "- uses: >\n          a/b@main",
    ],
)
def test_a_loose_action_is_found(step: str) -> None:
    assert workflow_problems("x.yml", with_step(step))[0]


def test_a_job_that_uses_a_loose_workflow_is_found() -> None:
    assert workflow_problems("x.yml", f"{HEAD}    uses: a/b/.github/workflows/w.yml@v1\n")[0]


@pytest.mark.parametrize(
    "step",
    [
        f"- uses: actions/checkout@{SHA} # v1.2.3",
        f"- uses: owner/repo/sub/path@{SHA} # v1.2.3",
        f"- uses: 'owner/repo@{SHA}' # v1.2.3",
        f"- {{uses: owner/repo@{SHA}}} # v1.2.3",
        "- uses: ./local-action",
        "- run: |\n          uses: a/b@main\n          cat <<'EOF'\n          x: &y\n          EOF",
        "- run: echo # uses: a/b@main",
        "# - uses: a/b@main\n        run: x",
    ],
)
def test_a_pinned_action_is_accepted(step: str) -> None:
    text = with_step(step.replace("# - uses", "- name: y\n      # - uses"))
    assert workflow_problems("x.yml", text) == ([], [])


@pytest.mark.parametrize("comment", ["", " # v6", " # pinned"])
def test_a_missing_version_comment_is_only_a_note(comment: str) -> None:
    problems, notes = workflow_problems("x.yml", with_step(f"- uses: a/b@{SHA}{comment}"))
    assert problems == []
    assert notes == [f"x.yml:6: a/b@{SHA} has no '# vX.Y.Z' comment"]


JOB = "    steps: [{run: x}]\n"
GOOD = HEAD + JOB
TOP = f"jobs:\n  a:\n{JOB}"


@pytest.mark.parametrize(
    "text",
    [
        TOP,
        f"permissions:\n{TOP}",
        f"permissions: write-all\n{TOP}",
        f"permissions: read-all\n{TOP}",
        f"permissions: {{}}\n{TOP}",
        f"permissions:\n  contents: write\n{TOP}",
        f"permissions:\n  contents: read\n  issues: read\n{TOP}",
        f"permissions: {{contents: read, id-token: write}}\n{TOP}",
        f"'permissions': write-all\n{TOP}",
        GOOD + "    permissions: write-all\n",
        GOOD + "    permissions:\n",
        GOOD + "    permissions:\n      contents: write\n",
        GOOD + "    permissions:\n\n      id-token: write\n",
        GOOD + '    "permissions": {issues: none}\n',
        GOOD + "  b: {steps: [{run: x}], permissions: write-all}\n",
        GOOD + "  b:\n",
        "permissions:\n  contents: read\n",
        "permissions:\n  contents: read\njobs: {}\n",
        "permissions:\n  contents: read\njobs: []\n",
        "- a\n",
        "a: &b c\n",
    ],
)
def test_wide_permissions_and_odd_shapes_are_found(text: str) -> None:
    assert workflow_problems("x.yml", text)[0]


TOP_WRONG = "top-level permissions must be exactly 'contents: read'"


@pytest.mark.parametrize(
    ("text", "problem"),
    [
        (f"name: x\npermissions: write-all\n{TOP}", f"x.yml:2: {TOP_WRONG}"),
        (TOP, f"x.yml:1: {TOP_WRONG}"),
        (
            GOOD + "    permissions:\n      contents: read\n      issues: write\n",
            "x.yml:8: job a: may not ask for issues: write",
        ),
        (GOOD + "    permissions: write-all\n", "x.yml:6: job a: permissions must be a mapping"),
        (
            "permissions:\n  contents: read\njobs: []\n",
            "x.yml:3: jobs must be a mapping with at least one job",
        ),
    ],
)
def test_a_problem_names_the_file_and_the_line(text: str, problem: str) -> None:
    assert workflow_problems("x.yml", text) == ([problem], [])


@pytest.mark.parametrize(
    "extra",
    [
        "",
        "    permissions: {}\n",
        "    permissions:\n      contents: none\n",
        "    permissions: {contents: 'read'}\n",
    ],
)
def test_narrow_permissions_are_accepted(extra: str) -> None:
    assert workflow_problems("x.yml", GOOD + extra) == ([], [])


@pytest.mark.parametrize(
    ("file", "job", "allowed"),
    [
        ("publish.yml", "publish", True),
        ("publish.yml", "build", False),
        ("ci.yml", "publish", False),
    ],
)
def test_the_id_token_exception_is_narrow(file: str, job: str, allowed: bool) -> None:
    text = GOOD.replace("  a:", f"  {job}:")
    text += "    permissions:\n      id-token: write\n      contents: read\n"
    assert (workflow_problems(file, text)[0] == []) is allowed


@pytest.mark.parametrize(
    ("text", "problem"),
    [
        (with_step(f"- Uses: a/b@{SHA} # v1.2.3"), "x.yml:6: key 'Uses' must be written 'uses'"),
        (with_step(f"- {{'USES': a/b@{SHA}}} # v1.2.3"), "x.yml:6: key 'USES' must be"),
        (f"{HEAD}    Uses: ./w.yml\n", "x.yml:5: key 'Uses' must be"),
        (GOOD + "    Permissions:\n      contents: write\n", "x.yml:6: key 'Permissions' must be"),
        (GOOD + '    "PERMISSIONS": {contents: read}\n', "x.yml:6: key 'PERMISSIONS' must be"),
        (f"Permissions: write-all\n{GOOD}", "x.yml:1: key 'Permissions' must be"),
        (GOOD + "Jobs:\n  b:\n    permissions: write-all\n", "x.yml:6: key 'Jobs' must be"),
        (GOOD + "    Steps:\n      - run: x\n", "x.yml:6: key 'Steps' must be"),
        (GOOD + "    permissions: {}\n    STEPS: []\n", "x.yml:7: key 'STEPS' must be"),
        (GOOD + "    permissions:\n      Contents: read\n", "x.yml:7: job a: may not ask for"),
        (GOOD.replace("contents", "Contents"), f"x.yml:1: {TOP_WRONG}"),
    ],
)
def test_a_key_with_capitals_is_one_problem(text: str, problem: str) -> None:
    (found,), notes = workflow_problems("x.yml", text)
    assert found.startswith(problem)
    assert notes == []


def test_a_loose_action_behind_a_key_with_capitals_is_two_problems() -> None:
    problems, _ = workflow_problems("x.yml", with_step("- Uses: actions/checkout@main"))
    assert problems == [
        "x.yml:6: key 'Uses' must be written 'uses'",
        "x.yml:6: 'actions/checkout@main' is not pinned to a full commit SHA",
    ]


NO_STEPS = "steps must be a list with at least one step"
NOTHING_TO_DO = "step 1 has neither uses nor run"


@pytest.mark.parametrize("permissions", ["", "    permissions: {contents: read}\n"])
@pytest.mark.parametrize(
    ("steps", "problem"),
    [
        ("steps: bad", NO_STEPS),
        ("steps:", NO_STEPS),
        ("steps: []", NO_STEPS),
        ("steps: {run: x}", NO_STEPS),
        ("steps: [run]", "step 1 is not a mapping"),
        ("steps: [{run: x}, y]", "step 2 is not a mapping"),
        ("steps:\n      - run: x\n      -", "step 2 is not a mapping"),
        ("steps:\n      - - run: x", "step 1 is not a mapping"),
        ("uses: ./w.yml\n    steps: bad", NO_STEPS),
        ("steps: [{}]", NOTHING_TO_DO),
        ("steps: [{name: x}]", NOTHING_TO_DO),
        ("steps: [{Run: x}]", NOTHING_TO_DO),
        ("steps: [{run: x}, {}]", "step 2 has neither uses nor run"),
    ],
)
def test_steps_that_are_no_list_of_mappings_are_found(
    steps: str, problem: str, permissions: str
) -> None:
    text = f"{HEAD}{permissions}    {steps}\n"
    line = text[: text.index("steps:")].count("\n") + 1
    assert workflow_problems("x.yml", text) == ([f"x.yml:{line}: job a: {problem}"], [])


@pytest.mark.parametrize(
    "step",
    [
        "- run: []",
        "- run: [echo hi]",
        "- run: {}",
        "- run: {x: y}",
        "- run:",
        "- run: # echo hi",
        "- run: ''",
        "- run: '  '",
        '- run: "\\t\\n"',
        "- run: |",
        "- run: ~",
        "- run: null",
        "- {name: x, run: }",
        "- uses: ./local-action\n        run: []",
    ],
)
def test_a_step_that_runs_nothing_is_found(step: str) -> None:
    problem = "x.yml:5: job a: step 1: run must be a command that is not empty"
    assert workflow_problems("x.yml", with_step(step)) == ([problem], [])


@pytest.mark.parametrize(
    "step",
    ["- run: echo hi", "- run: 'echo hi'", "- run: |\n          echo hi", "- run: 'null'"],
)
def test_a_step_that_runs_a_command_is_accepted(step: str) -> None:
    assert workflow_problems("x.yml", with_step(step)) == ([], [])


@pytest.mark.parametrize("body", ["{}", "{runs-on: x}", "{env: {uses: x, steps: y}}"])
def test_a_job_without_steps_or_a_workflow_is_found(body: str) -> None:
    text = f"permissions:\n  contents: read\njobs:\n  a: {body}\n"
    problems, _ = workflow_problems("x.yml", text)
    assert "x.yml:4: job a: has neither steps nor uses" in problems


@pytest.mark.parametrize("body", ["uses: ./w.yml", "steps: [{run: x}]", "steps:\n    - run: x"])
def test_a_job_with_steps_or_a_workflow_is_accepted(body: str) -> None:
    assert workflow_problems("x.yml", f"{HEAD}    {body}\n") == ([], [])


def test_a_variable_may_be_called_jobs_or_steps() -> None:
    text = GOOD + "    env:\n      JOBS: 4\n      STEPS: 2\n"
    assert workflow_problems("x.yml", text) == ([], [])


def test_the_exact_tree() -> None:
    text = (
        "\ufeff--- # start\r\n"
        "on:\r\n"
        "  push: {branches: [main, 'a''b',]} # both\r\n"
        "list:\r\n"
        "- key: ${{ a || b }} # note\r\n"
        '  url: "https://x/#\\t"\r\n'
        "- - x#y\r\n"
        "-\r\n"
        "  z:\r\n"
    )
    expected: Node = {
        "on": {"push": {"branches": [scalar("main", 3), scalar("a'b", 3, False, "both")]}},
        "list": [
            {
                "key": scalar("${{ a || b }}", 5, comment="note"),
                "url": scalar("https://x/#\t", 6, False),
            },
            [scalar("x#y", 7)],
            {"z": scalar("", 9)},
        ],
    }
    assert parse_yaml(text) == expected


@pytest.mark.parametrize(
    ("header", "body", "expected"),
    [
        ("|", "    a\n      # b\n\n    c\n\n", "a\n  # b\n\nc\n"),
        ("|-", "    a\n\n", "a"),
        ("|+", "    a\n\n", "a\n\n"),
        (">", "    a\n    b\n\n    c\n      d\n    e\n", "a b\nc\n  d\ne\n"),
        (">-", "    a\n    b\n", "a b"),
        ("|2", "      a\n", "  a\n"),
        ("| # why", "    a\n  # over\n", "a\n"),
        ("|", "", ""),
    ],
)
def test_a_block_is_text(header: str, body: str, expected: str) -> None:
    tree = parse_yaml(f"a:\n  b: {header}\n{body}c: d\n")
    assert isinstance(tree, dict)
    inner = tree["a"]
    assert isinstance(inner, dict)
    block = inner["b"]
    assert isinstance(block, Scalar)
    assert block.text == expected
    assert list(tree) == ["a", "c"]


def test_a_block_after_a_dash_ends_at_the_next_key_of_the_mapping() -> None:
    tree = parse_yaml("- run: |\n  uses: x\n- |\n  y\n")
    expected: Node = [
        {"run": scalar("", 1, False), "uses": scalar("x", 2)},
        scalar("y\n", 3, False),
    ]
    assert tree == expected


@pytest.mark.parametrize(
    "text",
    [
        "a:\n\tb: c\n",
        "a: b\n\t\nc:\n  \td\n",
        "a: 1\na: 2\n",
        "a: 1\n'a': 2\n",
        '{a: 1, "a": 2}\n',
        "a: &x b\n",
        "&x a: b\n",
        "a: *x\n",
        "a: !tag b\n",
        "a: !!str b\n",
        "<<: {a: b}\n",
        "{<<: x}\n",
        "? a\n: b\n",
        "%YAML 1.2\n---\na: b\n",
        "a: b\n---\nc: d\n",
        "a: b\n...\n",
        "--- a\n",
        "a: b\n  c\n",
        "a:\n  b\n  c\n",
        'a: "b\n  c"\n',
        "a: 'b\n",
        'a: "\\q"\n',
        'a: "\\x1"\n',
        'a: "\\U00110000"\n',
        "a: [b\n",
        "a: {b: c\n",
        "a: 'b' c\n",
        "a: 'b'#c\n",
        "a: [b] c\n",
        "a: [b]]\n",
        "a: [,]\n",
        "a: [b: c]\n",
        "a: {b}\n",
        "a: {b:c}\n",
        "a: [${{ x }}]\n",
        "a: [\nb]\n",
        "a: b: c\n",
        "a: b:\n",
        "a: - b\n",
        "a: @b\n",
        "a: `b\n",
        "a:\n    b: c\n  d: e\n",
        "a:\n- b\n  c: d\n",
        "- a\nb: c\n",
        "a: b\n- c\n",
        "a: |x\n  b\n",
        "|\nb\n",
        ">\nb\n",
        "a: [?b]\n",
        "a: {b\n: c}\n",
        "a: [:b]\n",
        "a: |\n    b\n  c\n",
        "a: |\n     \n  b\n",
        "a: b\rc: d\n",
        "a: b # \u2028uses: x\n",
        "a: b\x00\n",
        "",
        "# only a comment\n",
        "[" * 5000,
    ],
)
def test_what_is_not_understood_is_refused(text: str) -> None:
    with pytest.raises(YamlError, match=r"line \d+: "):
        parse_yaml(text)
