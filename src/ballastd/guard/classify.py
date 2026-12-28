"""Which processes are heavy work, and which trees they form. Pure but for :class:`Lineage`."""

from __future__ import annotations

import re
from collections.abc import Collection, Iterator, Mapping
from dataclasses import dataclass, field
from typing import Final

from ballastd.guard.model import ProcessKey, ProcessRow, Tree, TreeKind
from ballastd.guard.settings import GuardSettings

__all__ = [
    "SYSTEM_NAMES",
    "Lineage",
    "group",
    "is_daemon",
    "is_protected",
    "is_system",
    "program",
    "shown",
]

ORDER: Final = (
    TreeKind.TEST_RUNNER,
    TreeKind.MODEL_SERVER,
    TreeKind.COMPILER,
    TreeKind.VM,
    TreeKind.NODE,
)
_KEEPS: Final = (TreeKind.TEST_RUNNER, TreeKind.COMPILER)

SYSTEM_NAMES: Final = frozenset(
    {
        "init",
        "systemd",
        "systemd-journald",
        "systemd-logind",
        "systemd-udevd",
        "systemd-oomd",
        "dbus-daemon",
        "dbus-broker",
        "xorg",
        "xwayland",
        "gnome-shell",
        "kwin_wayland",
        "kwin_x11",
        "launchd",
        "kernel_task",
        "windowserver",
        "loginwindow",
        "system",
        "registry",
        "explorer",
        "csrss",
        "wininit",
        "winlogon",
        "services",
        "lsass",
        "smss",
        "dwm",
        "svchost",
        "fontdrvhost",
        "sihost",
        "sshd",
        "dockerd",
        "containerd",
        "containerd-shim",
        "containerd-shim-runc-v2",
        "rootlesskit",
    }
)
_OWN_NAMES: Final = frozenset({"ballast", "ballastd"})
"""Protect only as the root: a nested ``ballast guard`` must not protect the tree around it."""

_PYTHON: Final = re.compile(r"(?:python|pypy)[\d.]*[tw]?")
_UV_VALUES: Final = frozenset(
    {
        "--with",
        "--with-editable",
        "--with-requirements",
        "--python",
        "-p",
        "--project",
        "--directory",
        "--group",
        "--extra",
        "--env-file",
        "--package",
    }
)
_NODE_VALUES: Final = frozenset({"-r", "--require", "--loader", "--import", "--conditions", "-C"})
_STEM_KINDS: Final = (TreeKind.TEST_RUNNER, TreeKind.MODEL_SERVER)


def program(name: str) -> str:
    """The name as it is compared: small letters, without ``.exe``."""
    return name.lower().removesuffix(".exe")


def shown(name: str) -> str:
    """A program name that may be shown and logged."""
    plain = re.split(r"[/\\]", name)[-1]
    return re.sub(r"[\s=\x00-\x1f\x7f]", "_", plain)[:120] or "unknown"


def _basename(path: str) -> str:
    return re.split(r"[/\\]", path)[-1].lower()


def _script(path: str) -> Iterator[tuple[str, bool]]:
    name = _basename(path)
    yield program(name), False
    stem = re.sub(r"\.(?:py|pyw|js|mjs|cjs)$", "", name)
    if stem != name:
        yield stem, True


def _module(module: str) -> Iterator[tuple[str, bool]]:
    module = module.lower()
    yield module, False
    yield module.partition(".")[0], False


def _python(args: tuple[str, ...]) -> Iterator[tuple[str, bool]]:
    index = 0
    while index < len(args):
        arg = args[index]
        if arg == "-c" or arg.startswith("-c"):
            return
        if arg == "-m":
            if index + 1 < len(args):
                yield from _module(args[index + 1])
            return
        if arg.startswith("-m"):
            yield from _module(arg[2:])
            return
        if arg in ("-X", "-W"):
            index += 2
        elif arg.startswith("-"):
            index += 1
        else:
            yield from _script(arg)
            return


def _node(args: tuple[str, ...]) -> Iterator[tuple[str, bool]]:
    index = 0
    while index < len(args):
        arg = args[index]
        if arg in ("-e", "--eval", "-p", "--print"):
            return
        if arg in _NODE_VALUES:
            index += 2
        elif arg.startswith("-"):
            index += 1
        else:
            parts = [part for part in re.split(r"[/\\]", arg) if part]
            if "node_modules" in parts:
                after = parts[len(parts) - parts[::-1].index("node_modules") :]
                if after and after[0] == ".bin" and len(after) > 1:
                    yield program(after[1].lower()), False
                elif after:
                    scoped = after[0].startswith("@") and len(after) > 1
                    yield "/".join(after[: 2 if scoped else 1]).lower(), False
            yield from _script(arg)
            return


def _runner(args: tuple[str, ...], values: frozenset[str]) -> Iterator[tuple[str, bool]]:
    """The command that ``uv run`` or ``npx`` starts."""
    index = 0
    while index < len(args):
        arg = args[index]
        if arg in ("-m", "--module") and index + 1 < len(args):
            yield from _module(args[index + 1])
            return
        if arg in values:
            index += 2
        elif arg.startswith("-"):
            index += 1
        else:
            name = _basename(arg)
            yield program(name.split("@")[0] or name), False
            if _PYTHON.fullmatch(program(name)):
                yield from _python(args[index + 1 :])
            return


def _candidates(row: ProcessRow) -> Iterator[tuple[str, bool]]:
    name = program(row.name)
    yield name, False
    args = row.argv[1:]
    if _PYTHON.fullmatch(name):
        yield from _python(args)
    elif name in ("node", "nodejs"):
        yield from _node(args)
    elif name == "uv" and "run" in args:
        yield from _runner(args[args.index("run") + 1 :], _UV_VALUES)
    elif name == "npx":
        yield from _runner(args, frozenset({"-p", "--package"}))


def is_daemon(row: ProcessRow) -> bool:
    """Whether this is ``ballastd serve``, of whatever installation."""
    return "serve" in row.argv and any(name in _OWN_NAMES for name, _ in _candidates(row))


def is_system(row: ProcessRow) -> bool:
    """A system program or a daemon of ours."""
    return program(row.name) in SYSTEM_NAMES or is_daemon(row)


def is_protected(row: ProcessRow, settings: GuardSettings) -> bool:
    """Whether a tree with this process in it is only ever shown, because of its name."""
    names = _candidates(row)
    return is_system(row) or any(_fits(settings.protected_names, name) for name, _ in names)


def _fits(patterns: tuple[str, ...], name: str) -> bool:
    return any(
        name.startswith(each[:-1]) if each.endswith("*") else name == each for each in patterns
    )


def _matched(found: tuple[tuple[str, bool], ...], settings: GuardSettings) -> TreeKind | None:
    for kind in ORDER:
        patterns = settings.names(kind)
        for name, stem in found:
            if (not stem or kind in _STEM_KINDS) and _fits(patterns, name):
                return kind
    return None


@dataclass(frozen=True, slots=True)
class _Seen:
    root: ProcessKey
    kind: TreeKind
    name: str
    names: tuple[str, ...] = ()
    """All that the first process matched by, which still counts after it has ended."""


@dataclass(slots=True)
class Lineage:
    """Which tree each process was in, so that one whose parent has gone stays in it."""

    seen: dict[ProcessKey, _Seen] = field(default_factory=dict)

    def clear(self) -> None:
        self.seen.clear()


def _left(before: _Seen, rows: Mapping[int, ProcessRow], tickets: Mapping[ProcessKey, str]) -> bool:
    """A test run, build or launch whose first process has ended, so the parent is new."""
    root = rows.get(before.root.pid)
    gone = root is None or root.key != before.root
    return gone and (before.kind in _KEEPS or before.root in tickets)


def _parents(rows: Mapping[int, ProcessRow]) -> dict[int, int]:
    """Parent edges that can be true: a parent is never younger than its child."""
    found: dict[int, int] = {}
    for pid, row in rows.items():
        parent = rows.get(row.parent)
        if parent is not None and row.parent != pid and parent.key.started <= row.key.started:
            found[pid] = row.parent
    return found


def _order(rows: Mapping[int, ProcessRow], parents: Mapping[int, int]) -> list[int]:
    """Parents before their children; a cycle is cut."""
    order: list[int] = []
    done: set[int] = set()
    for pid in rows:
        chain: list[int] = []
        walking: set[int] = set()
        current: int | None = pid
        while current is not None and current not in done and current not in walking:
            chain.append(current)
            walking.add(current)
            current = parents.get(current)
        order.extend(reversed(chain))
        done.update(chain)
    return order


def group(
    rows: Collection[ProcessRow],
    settings: GuardSettings,
    *,
    tickets: Mapping[ProcessKey, str],
    untouchable: Collection[int],
    lineage: Lineage | None = None,
) -> tuple[Tree, ...]:
    """The trees of heavy work, each process in one at most.

    A tree starts at a ticket's process or at the highest match and goes down only. A match
    of another kind below starts its own tree, but below a test runner, a compiler or a
    ticket everything stays. With a ``lineage`` a process stays in its tree after its parent
    has gone."""
    lineage = lineage if lineage is not None else Lineage()
    by_pid = {row.key.pid: row for row in rows}
    parents = _parents(by_pid)
    kept = set(untouchable)
    own: dict[int, tuple[tuple[str, bool], ...]] = {}
    of: dict[int, _Seen] = {}
    for pid in _order(by_pid, parents):
        row = by_pid[pid]
        own[pid] = tuple(_candidates(row))
        parent = parents.get(pid)
        above = of.get(parent) if parent is not None else None
        match = _matched(own[pid], settings)
        before = lineage.seen.get(row.key)
        if before is not None and (above is None or _left(before, by_pid, tickets)):
            above = before
        stays = above is not None and (
            above.root in tickets or above.kind in _KEEPS or match in (None, above.kind)
        )
        names = tuple(name for name, _ in own[pid])
        if row.key in tickets:
            of[pid] = _Seen(row.key, match or TreeKind.OTHER, shown(row.name), names)
        elif above is not None and stays:
            of[pid] = above
        elif match is not None:
            of[pid] = _Seen(row.key, match, shown(row.name), names)
    lineage.seen = {by_pid[pid].key: seen for pid, seen in of.items()}
    members: dict[ProcessKey, list[ProcessRow]] = {}
    heads: dict[ProcessKey, _Seen] = {}
    for pid, seen in of.items():
        heads[seen.root] = seen
        members.setdefault(seen.root, []).append(by_pid[pid])
    trees = []
    for root in sorted(members):
        rows_of = sorted(members[root], key=lambda row: row.key != root)
        trees.append(
            Tree(
                root=root,
                kind=heads[root].kind,
                name=heads[root].name,
                members=tuple(rows_of),
                ticket_id=tickets.get(root),
                protected=_protected(heads[root], rows_of, own, settings, kept),
            )
        )
    return tuple(trees)


def _protected(
    head: _Seen,
    members: list[ProcessRow],
    names: Mapping[int, tuple[tuple[str, bool], ...]],
    settings: GuardSettings,
    untouchable: set[int],
) -> str | None:
    if any(not row.mine for row in members):
        return "another user's process"
    if any(row.key.pid in untouchable for row in members):
        return "ballastd or a declared workload"
    for row in members:
        name = program(row.name)
        if name in SYSTEM_NAMES or (row.key == head.root and name in _OWN_NAMES):
            return "a system program"
        if any(_fits(settings.protected_names, each) for each, _ in names[row.key.pid]):
            return "a protected program"
    if any(_fits(settings.protected_names, each) for each in head.names):
        return "a protected program"
    return None
