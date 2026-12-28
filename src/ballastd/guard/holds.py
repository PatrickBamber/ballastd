"""What the guard has paused or lowered, on disk, so that it can always be undone.

A record is written before its process is changed, and leaves the file only after the
change was undone or the process was gone.
"""

from __future__ import annotations

import json
import os
import time
from collections.abc import Collection, Iterator, Mapping
from contextlib import suppress
from dataclasses import dataclass, field
from pathlib import Path
from typing import Final

from ballastd import hostos
from ballastd.errors import ProbeError
from ballastd.guard import classify
from ballastd.guard.model import (
    ControlError,
    GuardHost,
    ProcessControl,
    ProcessGone,
    ProcessKey,
    ProcessRow,
)
from ballastd.guard.windows import BELOW_NORMAL_PRIORITY_CLASS

__all__ = [
    "FILE_NAME",
    "MOST_HOLDS",
    "Hold",
    "Journal",
    "born_of",
    "heirs",
    "inherited",
    "release",
    "shared",
    "undo",
]

FILE_NAME: Final = "guard-held.json"
BAD_NAME: Final = "guard-held.bad"
MOST_HOLDS: Final = 4096
_MOST_BYTES: Final = 2 * 2**20
_MOST_PRIORITIES: Final = 8192
"""Linux records each thread whose priority differs from that of the main one."""
_FEATURE: Final = "the guard's journal"


@dataclass(frozen=True, slots=True)
class Hold:
    """A process that is paused or lowered. One that is neither is below a lowered one but
    did not get its priority from it, or is never to be changed: it is left alone."""

    key: ProcessKey
    boot_id: str
    paused: bool = False
    lowered: bool = False
    previous: Mapping[str, int] = field(default_factory=dict)
    """What restores the priority."""


def _number(value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not -(2**63) <= value < 2**63:
        raise ValueError("not a number")
    return value


def _read(raw: object) -> Hold:
    if not isinstance(raw, dict) or set(raw) - {"exact"} != {
        "pid",
        "started",
        "boot_id",
        "paused",
        "lowered",
        "previous",
    }:
        raise ValueError("not a record")
    previous = raw["previous"]
    boot_id, paused, lowered = raw["boot_id"], raw["paused"], raw["lowered"]
    exact = raw.get("exact")
    if exact is not None and not isinstance(exact, bool):
        raise ValueError("not a record")
    if not isinstance(previous, dict) or len(previous) > _MOST_PRIORITIES:
        raise ValueError("no priority")
    if not isinstance(boot_id, str) or not isinstance(paused, bool):
        raise ValueError("not a record")
    if not isinstance(lowered, bool) or _number(raw["pid"]) <= 1:
        raise ValueError("not a record")
    return Hold(
        ProcessKey(_number(raw["pid"]), _number(raw["started"]), exact),
        boot_id,
        paused,
        lowered,
        {str(name): _number(value) for name, value in previous.items()},
    )


class Journal:
    def __init__(self, path: Path) -> None:
        self.path = path

    def load(self) -> tuple[tuple[Hold, ...], str | None]:
        """The records and, if the file was damaged, what to tell; it is then moved aside.

        Raises :class:`OSError` if the file is there but cannot be read. Nobody knows then what
        it holds, so it must not be taken for empty, nor be replaced."""
        try:
            fd = hostos.open_private(self.path, os.O_RDONLY, _FEATURE)
            with os.fdopen(fd, "rb") as handle:
                data = handle.read(_MOST_BYTES + 1)
        except FileNotFoundError:
            return (), None
        try:
            if len(data) > _MOST_BYTES:
                raise ValueError("too large")
            raw = json.loads(data)
            if not isinstance(raw, list) or len(raw) > MOST_HOLDS:
                raise ValueError("not a list")
            return tuple(_read(each) for each in raw), None
        except (ValueError, RecursionError):
            with suppress(OSError):
                self.path.replace(self.path.with_name(BAD_NAME))
            return (), f"the guard's journal was damaged and is now {BAD_NAME}"

    def save(self, holds: Collection[Hold]) -> None:
        """Atomic and durable. Raises :class:`OSError` and leaves the old file if it cannot."""
        if len(holds) > MOST_HOLDS:
            raise OSError("too many processes to record")
        if any(len(each.previous) > _MOST_PRIORITIES for each in holds):
            raise OSError("too many threads to record")
        data = json.dumps(
            [
                {
                    "pid": each.key.pid,
                    "started": each.key.started,
                    **({} if each.key.exact is None else {"exact": each.key.exact}),
                    "boot_id": each.boot_id,
                    "paused": each.paused,
                    "lowered": each.lowered,
                    "previous": dict(each.previous),
                }
                for each in holds
            ]
        ).encode()
        if len(data) + sum(each.paused + each.lowered for each in holds) > _MOST_BYTES:
            raise OSError("too much to record")
        temporary = self.path.with_name(f".guard-held-{os.getpid()}.tmp")
        temporary.unlink(missing_ok=True)
        fd = hostos.open_private(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, _FEATURE)
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(data)
                handle.flush()
                os.fsync(handle.fileno())
            self._replace(temporary)
        finally:
            temporary.unlink(missing_ok=True)
        hostos.sync_directory(self.path.parent)

    def _replace(self, temporary: Path) -> None:
        for _ in range(5):
            try:
                temporary.replace(self.path)
                return
            except PermissionError:
                time.sleep(0.02)
        temporary.replace(self.path)


def shared(previous: Mapping[str, int]) -> dict[str, int]:
    """What also holds for a child: all but the figures of single threads."""
    return {name: value for name, value in previous.items() if ":" not in name}


def inherited(above: Mapping[str, int], own: Mapping[str, int]) -> dict[str, int]:
    """What to restore of a process that a lowered one started: what its parent had, unless
    it has since been given a priority of its own (``own`` is what it has now)."""
    found = {**shared(above), **own}
    if "nice" in above and found["nice"] > above["nice"]:
        found["nice"] = above["nice"]
    if "priority_class" in above and found["priority_class"] == BELOW_NORMAL_PRIORITY_CLASS:
        found["priority_class"] = above["priority_class"]
    return found


def heirs(
    sources: Collection[ProcessKey],
    rows: Collection[ProcessRow],
    skip: Collection[ProcessKey] = (),
) -> Iterator[tuple[ProcessRow, ProcessKey]]:
    """Every descendant of ``sources`` with the source it comes from, parents first.

    What is in ``skip`` or belongs to another user is left out, with what is below it."""
    children: dict[int, list[ProcessRow]] = {}
    for row in rows:
        children.setdefault(row.parent, []).append(row)
    queue = [(row, row.key) for row in rows if row.key in sources]
    seen = {key for _, key in queue}
    while queue:
        parent, source = queue.pop()
        for row in children.get(parent.key.pid, ()):
            if row.key in seen or row.key in skip or not row.mine:
                continue
            if row.key.started >= parent.key.started:
                seen.add(row.key)
                queue.append((row, source))
                yield row, source


def born_of(
    records: Collection[Hold], rows: Collection[ProcessRow], skip: Collection[ProcessKey] = ()
) -> tuple[Hold, ...]:
    """Records for what lowered processes started and nothing was written down for.

    A child inherits the lowered priority of its parent. System programs, a daemon of ours
    and this process are left alone, as is what is in ``skip``, with what they started."""
    lowered = {each.key: each for each in records if each.lowered}
    known = {each.key for each in records} | set(skip)
    known |= {row.key for row in rows if row.key.pid == os.getpid() or classify.is_system(row)}
    return tuple(
        Hold(row.key, lowered[source].boot_id, lowered=True, previous=previous)
        for row, source in heirs(lowered.keys(), rows, known)
        if (previous := shared(lowered[source].previous))
    )


def release(
    holds: Collection[Hold], control: ProcessControl, boot_id: str
) -> tuple[tuple[Hold, ...], tuple[str, ...]]:
    """Resumes and restores, the last record first.

    Gives back the records that still have to be undone, and why."""
    left: list[Hold] = []
    problems: list[str] = []
    for hold in reversed(tuple(holds)):
        if hold.boot_id != boot_id:
            continue
        paused, lowered = hold.paused, hold.lowered
        try:
            if paused:
                control.resume(hold.key)
                paused = False
            if lowered:
                control.restore(hold.key, hold.previous)
                lowered = False
        except ProcessGone:
            control.forget(hold.key)
            continue
        except (ControlError, OSError) as exc:
            problems.append(f"process {hold.key.pid} could not be released: {exc}")
            left.append(Hold(hold.key, boot_id, paused, lowered, hold.previous))
    return tuple(reversed(left)), tuple(problems)


def undo(
    records: Collection[Hold],
    host: GuardHost,
    boot_id: str,
    skip: Collection[ProcessKey] = (),
) -> tuple[tuple[Hold, ...], frozenset[ProcessKey], tuple[str, ...]]:
    """Releases ``records``, then what the lowered ones started and nobody recorded, but for
    ``skip``.

    The list of processes is read only once all that is recorded was released, so that a
    slow one holds up nothing. Gives back the records that still have to be undone, what has
    its own priority (again), and the problems."""
    left, problems = release(records, host.control, boot_id)
    current = [each for each in records if each.boot_id == boot_id]
    if any(each.lowered for each in current):
        try:
            born = born_of(current, host.table.read(), skip)
        except (ProbeError, ControlError, OSError) as exc:
            problems = (*problems, f"the processes cannot be read: {exc}")
        else:
            more, failed = release(born, host.control, boot_id)
            left, problems = (*left, *more), (*problems, *failed)
            current += born
    low = {each.key for each in left if each.lowered}
    return left, frozenset(each.key for each in current if each.key not in low), problems
