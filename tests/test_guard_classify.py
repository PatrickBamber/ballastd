"""Which processes are heavy work, and which trees they form."""

from __future__ import annotations

import pytest

from ballastd.guard.classify import Lineage, group, shown
from ballastd.guard.model import ProcessKey, ProcessRow, Tree, TreeKind
from ballastd.guard.settings import GuardSettings

SETTINGS = GuardSettings()


def row(
    pid: int,
    name: str,
    *argv: str,
    parent: int = 1,
    started: int | None = None,
    mine: bool = True,
) -> ProcessRow:
    return ProcessRow(
        key=ProcessKey(pid, pid if started is None else started),
        parent=parent,
        name=name,
        argv=argv or (name,),
        memory=pid,
        mine=mine,
    )


def trees(
    *rows: ProcessRow,
    settings: GuardSettings = SETTINGS,
    tickets: dict[ProcessKey, str] | None = None,
    untouchable: tuple[int, ...] = (),
    lineage: Lineage | None = None,
) -> tuple[Tree, ...]:
    return group(rows, settings, tickets=tickets or {}, untouchable=untouchable, lineage=lineage)


def shape(found: tuple[Tree, ...]) -> list[tuple[str, list[int]]]:
    return [(tree.kind.value, [each.key.pid for each in tree.members]) for tree in found]


@pytest.mark.parametrize(
    ("name", "argv", "kind"),
    [
        ("pytest", ("pytest",), "test_runner"),
        ("PyTest.EXE", ("pytest.exe",), "test_runner"),
        ("python3.11", ("python3.11", "-m", "pytest", "-n", "8"), "test_runner"),
        ("python", ("python", "-X", "utf8", "-W", "error", "-mpytest"), "test_runner"),
        ("python", ("python", "/srv/app/bin/pytest"), "test_runner"),
        ("python.exe", ("python.exe", "C:\\srv\\Scripts\\pytest.py"), "test_runner"),
        ("uv", ("uv", "run", "--with", "x", "pytest", "-q"), "test_runner"),
        ("uv", ("uv", "run", "python", "-m", "tox"), "test_runner"),
        ("npx", ("npx", "-y", "vitest@2.1.0", "run"), "test_runner"),
        ("node", ("node", "/srv/w/node_modules/.bin/vitest"), "test_runner"),
        ("node", ("node", "/srv/w/node_modules/jest/bin/jest.js"), "test_runner"),
        ("node", ("node", "server.js"), "node"),
        ("python3", ("python3", "-m", "mlx_lm.server"), "model_server"),
        ("qemu-system-x86_64", (), "vm"),
        ("gcc-13", (), "compiler"),
        ("cargo", ("cargo", "build"), "compiler"),
    ],
)
def test_matches_by_name_and_interpreter(name: str, argv: tuple[str, ...], kind: str) -> None:
    assert shape(trees(row(10, name, *argv))) == [(kind, [10])]


@pytest.mark.parametrize(
    ("name", "argv"),
    [
        ("python", ("python", "train.py", "pytest")),
        ("python", ("python", "-c", "import pytest", "pytest")),
        ("grep", ("grep", "pytest")),
        ("bash", ("bash", "-c", "pytest")),
        ("node_exporter", ()),
    ],
)
def test_does_not_match(name: str, argv: tuple[str, ...]) -> None:
    assert trees(row(10, name, *argv)) == ()


def test_the_shell_above_is_not_in_the_tree_and_xdist_workers_are_by_descent() -> None:
    found = trees(
        row(10, "zsh"),
        row(11, "pytest", parent=10),
        row(12, "python", "python", "-c", "import sys;exec(eval(sys.stdin.readline()))", parent=11),
        row(13, "gcc", parent=12),
    )
    assert shape(found) == [("test_runner", [11, 12, 13])]


def test_another_kind_below_roots_its_own_tree() -> None:
    found = trees(
        row(10, "node", "node", "agent.js"),
        row(11, "pytest", parent=10),
        row(12, "node", parent=11),
        row(13, "node", parent=10),
    )
    assert shape(found) == [("node", [10, 13]), ("test_runner", [11, 12])]


def test_a_ticket_roots_a_tree_and_keeps_what_is_below() -> None:
    wrapper = row(9, "ballast", "ballast", "guard", "--", "make")
    command = row(10, "sh", parent=9)
    found = trees(wrapper, command, row(11, "node", parent=10), tickets={command.key: "grd-1"})
    assert [(tree.kind, tree.ticket_id) for tree in found] == [(TreeKind.OTHER, "grd-1")]
    assert shape(found) == [("other", [10, 11])]


def test_an_orphan_stays_in_its_tree_while_it_lives() -> None:
    lineage = Lineage()
    runner, worker = row(10, "pytest"), row(11, "python", parent=10)
    trees(runner, worker, lineage=lineage)
    orphan = row(11, "python", parent=1)
    found = trees(orphan, lineage=lineage)
    assert shape(found) == [("test_runner", [11])]
    assert found[0].root == runner.key
    assert trees(row(11, "python", started=99), lineage=lineage) == ()


def test_a_reused_parent_pid_is_no_parent_and_cycles_end() -> None:
    later = row(10, "pytest", started=100)
    older = row(11, "python", parent=10, started=5)
    assert shape(trees(later, older)) == [("test_runner", [10])]
    assert trees(row(0, "idle", parent=0, started=0)) == ()
    assert trees(row(2, "a", parent=3, started=1), row(3, "b", parent=2, started=1)) == ()


@pytest.mark.parametrize(
    ("extra", "reason"),
    [
        (row(11, "x", parent=10, mine=False), "another user's process"),
        (row(11, "x", parent=10), "ballastd or a declared workload"),
        (row(11, "svchost.exe", parent=10), "a system program"),
    ],
)
def test_protected(extra: ProcessRow, reason: str) -> None:
    untouchable = (11,) if reason.startswith("ballastd") else ()
    assert trees(row(10, "pytest"), extra, untouchable=untouchable)[0].protected == reason


def test_protected_names_and_nested_wrappers() -> None:
    settings = GuardSettings(protected_names=("keep*",))
    assert (
        trees(row(10, "pytest"), row(11, "keeper", parent=10), settings=settings)[0].protected
        == "a protected program"
    )
    assert trees(row(10, "pytest"), row(11, "ballast", parent=10))[0].protected is None
    assert trees(row(10, "ballast"), tickets={ProcessKey(10, 10): "grd-1"})[0].protected


def test_shown_names_hold_no_path_or_argument() -> None:
    assert shown("/srv/a/Code Helper") == "Code_Helper"
    assert shown("x=1") == "x_1"


def test_a_process_that_execs_into_heavy_work_gets_its_own_tree() -> None:
    lineage = Lineage()
    agent = row(10, "node", "node", "agent.js")
    trees(agent, row(11, "bash", parent=10), lineage=lineage)
    found = trees(agent, row(11, "pytest", parent=10), lineage=lineage)
    assert shape(found) == [("node", [10]), ("test_runner", [11])]


WORKER = ("python", "-c", "import sys;exec(eval(sys.stdin.readline()))")


@pytest.mark.parametrize(
    "argv",
    [
        ("python", "-m", "pytest"),
        ("python3.12", "-m", "pytest"),
        ("python", "/srv/a/.venv/bin/pytest", "-n", "4"),
        ("uv", "run", "pytest"),
    ],
)
def test_ways_to_start_pytest(argv: tuple[str, ...]) -> None:
    assert shape(trees(row(10, argv[0], *argv))) == [("test_runner", [10])]


@pytest.mark.parametrize("parent", ["bash", "zsh", "tmux", "code", "claude", "gnome-terminal-"])
def test_whoever_started_the_tests_is_not_in_their_tree(parent: str) -> None:
    found = trees(row(10, parent), row(11, "pytest", parent=10), row(12, *WORKER, parent=11))
    assert shape(found) == [("test_runner", [11, 12])]
    assert found[0].memory == 23


def test_a_model_server_and_its_runner_are_one_tree() -> None:
    found = trees(row(10, "ollama", "ollama", "serve"), row(11, "llama-server", parent=10))
    assert shape(found) == [("model_server", [10, 11])]


@pytest.mark.parametrize(
    "names",
    [
        ("colima", "limactl", "qemu-system-aarch64"),
        ("com.apple.Virtualization.VirtualMachine",),
    ],
)
def test_virtual_machines(names: tuple[str, ...]) -> None:
    rows = [row(10 + n, name, parent=9 + n) for n, name in enumerate(names)]
    assert shape(trees(*rows)) == [("vm", [each.key.pid for each in rows])]


@pytest.mark.parametrize(("parent", "child"), [("cargo", "rustc"), ("make", "cc"), ("ninja", "cc")])
def test_builds_keep_their_compilers(parent: str, child: str) -> None:
    found = trees(row(10, parent), row(11, child, parent=10))
    assert shape(found) == [("compiler", [10, 11])]


@pytest.mark.parametrize("name", ["dockerd", "containerd", "containerd-shim-runc-v2"])
def test_container_services_are_never_acted_on(name: str) -> None:
    assert trees(row(10, name)) == ()
    assert trees(row(10, "pytest"), row(11, name, parent=10))[0].protected == "a system program"


def test_a_worker_of_a_dead_controller_stays_below_a_new_parent() -> None:
    lineage = Lineage()
    agent = row(5, "node", "node", "agent.js")
    runner, worker = row(10, "pytest"), row(11, *WORKER, parent=10)
    trees(agent, runner, worker, lineage=lineage)
    found = trees(agent, row(11, *WORKER, parent=5), lineage=lineage)
    assert shape(found) == [("node", [5]), ("test_runner", [11])]
