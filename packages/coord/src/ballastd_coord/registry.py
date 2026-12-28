"""Which jobs there are. Each has a small file, and is alive as long as it holds the lock on it.

The system lets go of the lock when the process ends, however that happens. So no process ID has
to be judged, which would go wrong between containers.
"""

from __future__ import annotations

import json
import os
import sys
import time
import uuid
from collections.abc import Iterator, Mapping
from contextlib import contextmanager, suppress
from dataclasses import asdict, dataclass, fields, replace
from pathlib import Path
from typing import Final, TypeGuard

from ballastd_coord import filelock
from ballastd_coord.critical import MOST_IDS, TIERS, identifiers
from ballastd_coord.queuepolicy import POLICIES

__all__ = ["Entry", "Job", "LinksUnreadable", "Registry"]

_LARGEST: Final = 16384
_THREADS_KEPT: Final = 256
_LATEST: Final = 1e12
_POLICY_KEPT_S: Final = 600.0
_WHY: Final = 240
"""Characters of a reason. The file of a job has to stay below what is read of it, also if each
of them takes twelve bytes, or the job would not be on the list."""
_LARGEST_NOTE: Final = 256 * 1024
_ENDED_KEPT: Final = 512
_LARGEST_LINKS: Final = 4 * 2**20
_TRIES: Final = 5
_PAUSE_S: Final = 0.02


class LinksUnreadable(OSError):
    """Who blocks whom is not known, so no job may start: it could be one that is blocked."""


def _is_time(value: object) -> TypeGuard[float]:
    """Of a file that anything may have damaged. JSON has integers that no float can hold."""
    return isinstance(value, int | float) and not isinstance(value, bool) and 0 <= value <= _LATEST


@dataclass(frozen=True, slots=True)
class Job:
    """What others may know about a job: never its arguments, which can hold secrets."""

    id: str
    kind: str
    name: str
    state: str = "waiting"
    """``waiting``, ``running`` or ``paused`` (in ``bcoord checkpoint``)."""
    why: str = ""
    memory_bytes: int = 0
    held_by_ballastd: bool = False
    pid: int = 0
    """Its own process while it runs, only to measure what its children use."""
    parent: str = ""
    thread: str = ""
    """The agent thread it runs for, as its caller says."""
    run_id: str = ""
    since: float = 0.0
    priority: int = 0
    estimate_s: float = 0.0
    """How long it will take, as its caller says. 0: it did not say."""
    longest_s: float = 0.0
    """How long it waits at most."""
    tier: str = ""
    """Its priority tier. Empty: its caller did not say, so ``queue.default_tier`` counts."""
    depends_on: tuple[str, ...] = ()
    blocks: tuple[str, ...] = ()
    """What its caller declared, as IDs."""
    blocked_on: tuple[str, ...] = ()
    """Those that it still waits for, also because they named it with ``--blocks``."""
    ready_at: float = 0.0
    """When the last of them ended. 0: it never waited for one, or still does."""
    submitted: str = ""
    """The ID of the submitted job that this is the ``bcoord run`` of."""

    @property
    def node(self) -> str:
        """The ID that dependencies use."""
        return self.submitted or self.id

    @property
    def joined(self) -> float:
        """Since when it waits for its turn. Time spent on dependencies does not count."""
        return self.ready_at or self.since


_LISTS: Final = ("depends_on", "blocks", "blocked_on")


def _ids(value: object) -> tuple[str, ...]:
    """A list of job IDs from a file. ``ValueError`` if it is something else."""
    if not isinstance(value, list) or not all(isinstance(each, str) for each in value):
        raise ValueError("no list of job IDs")
    return identifiers(value, 3 * MOST_IDS)


def _parse(text: str) -> Job | None:
    try:
        data = json.loads(text)
        names = {f.name for f in fields(Job)}
        found = {key: value for key, value in data.items() if key in names}
        for name in _LISTS:
            found[name] = _ids(found.get(name, []))
        job = Job(**found)
    except (ValueError, TypeError, AttributeError):
        return None
    default = Job("", "", "")
    same = all(
        isinstance(
            getattr(job, f.name),
            (int, float) if f.type == "float" else type(getattr(default, f.name)),
        )
        for f in fields(Job)
    )
    return job if same and (job.tier in TIERS or not job.tier) else None


class Entry:
    """This process's own job. It leaves the list on :meth:`close`, or when the process ends."""

    def __init__(self, registry: Registry, path: Path, descriptor: int, job: Job) -> None:
        self._registry = registry
        self._path = path
        self._descriptor = descriptor
        self.job = job

    def update(self, **changes: object) -> None:
        """Only while :meth:`Registry.locked` is held."""
        self.job = replace(self.job, **changes)  # type: ignore[arg-type]
        self._registry.write(self._descriptor, self.job)

    def close(self, state: str = "failed", why: str = "") -> None:
        with self._registry.locked():
            self.leave(state, why)

    def leave(self, state: str = "failed", why: str = "") -> None:
        """Writes down how the job ended and takes it off the list, in one step for all others.
        Only while :meth:`Registry.locked` is held."""
        try:
            self._registry.note_end(self.job, state, why)
        finally:
            os.close(self._descriptor)
            _remove(self._path)


def _remove(path: Path) -> None:
    """Only a closed file can be removed on Windows, and another program may still hold it open.
    A file that stays has no lock, so it is not on the list and goes another time."""
    with suppress(OSError):
        path.unlink(missing_ok=True)


def _open(path: Path, flags: int = 0) -> int:
    return os.open(path, filelock.open_flags(os.O_RDWR | flags), 0o600)


def _read(descriptor: int) -> str:
    os.lseek(descriptor, 0, os.SEEK_SET)
    return os.read(descriptor, _LARGEST).decode(errors="replace")


class Registry:
    def __init__(self, directory: Path) -> None:
        self.directory = directory
        self._jobs = directory / "jobs"

    def _prepare(self) -> None:
        self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        self._jobs.mkdir(mode=0o700, exist_ok=True)
        if sys.platform != "win32":
            for path in (self.directory, self._jobs):
                found = path.stat()
                if found.st_uid != os.geteuid():
                    raise PermissionError("the state directory belongs to another user")
                if found.st_mode & 0o077:
                    path.chmod(0o700)

    @contextmanager
    def locked(self) -> Iterator[None]:
        """One decision at a time, across all processes of this user."""
        self._prepare()
        descriptor = _open(self.directory / "lock", os.O_CREAT)
        try:
            filelock.exclusive(descriptor)
            yield
        finally:
            os.close(descriptor)

    @staticmethod
    def write(descriptor: int, job: Job) -> None:
        """Spaces fill up to the old size, as a file is not shrunk under somebody's lock."""
        job = replace(job, why=job.why[:_WHY])
        data = json.dumps(asdict(job)).encode().ljust(os.fstat(descriptor).st_size)
        os.lseek(descriptor, 0, os.SEEK_SET)
        while data:
            data = data[os.write(descriptor, data) :]

    def add(self, job: Job) -> Entry:
        """Only while :meth:`locked` is held."""
        job = replace(job, id=uuid.uuid4().hex[:12], since=time.time())
        path = self._jobs / f"{job.id}.json"
        descriptor = _open(path, os.O_CREAT | os.O_EXCL)
        if not filelock.try_exclusive(descriptor):
            os.close(descriptor)
            raise OSError("the file of the job is locked by another program")
        self.write(descriptor, job)
        return Entry(self, path, descriptor, job)

    def jobs(self) -> list[Job]:
        """All that are alive, the oldest first. Only while :meth:`locked` is held."""
        found = []
        for path in self._jobs.glob("*.json"):
            try:
                descriptor = _open(path)
            except OSError:
                continue
            try:
                stale = filelock.try_exclusive(descriptor)
                if not stale:
                    job = _parse(_read(descriptor))
                    if job is not None and job.id == path.stem:
                        found.append(job)
            finally:
                os.close(descriptor)
            if stale:
                _remove(path)
        return sorted(found, key=lambda job: (job.since, job.id))

    def turns(self) -> dict[str, float]:
        """When a job of each thread last got its turn. Only while :meth:`locked` is held."""
        data = self._note("turns.json")
        return {thread: float(at) for thread, at in data.items() if _is_time(at)}

    def policy(self) -> str | None:
        """What ballastd last said to any job, if that is not long ago. All jobs read it here:
        two that remember different orders would wait for each other. Only while
        :meth:`locked` is held."""
        data = self._note("policy.json")
        name, at = data.get("policy"), data.get("at")
        if not _is_time(at) or not 0 <= time.time() - at <= _POLICY_KEPT_S:
            return None
        return name if isinstance(name, str) and name in POLICIES else None

    def note_policy(self, name: str) -> None:
        """Only while :meth:`locked` is held."""
        self._replace("policy.json", {"policy": name, "at": time.time()})

    def _note(self, name: str) -> dict[str, object]:
        """What a file of :meth:`_replace` holds. Nothing, if it is damaged in any way."""
        try:
            with (self.directory / name).open("rb") as file:
                data = json.loads(file.read(_LARGEST_NOTE))
        except (OSError, ValueError, RecursionError):
            return {}
        return data if isinstance(data, dict) else {}

    def _replace(self, name: str, data: object) -> None:
        with suppress(OSError):
            self._must_replace(name, data)

    def _must_replace(self, name: str, data: object) -> None:
        """All of it or nothing. On Windows another program may hold the file for a moment."""
        fresh = self.directory / f"{name}.new"
        for left in reversed(range(_TRIES)):
            try:
                fresh.write_text(json.dumps(data), encoding="utf-8")
                fresh.replace(self.directory / name)
                return
            except PermissionError:
                if not left:
                    raise
                time.sleep(_PAUSE_S)

    def ended(self) -> dict[str, dict[str, str]]:
        """How the newest jobs of ``bcoord run`` ended. One that is not here did not succeed, as
        far as anybody knows. Only while :meth:`locked` is held."""
        names = ("state", "submitted", "why")
        return {
            job_id: {name: str(found.get(name, "")) for name in names}
            for job_id, found in self._note("ended.json").items()
            if isinstance(found, dict)
        }

    def note_end(self, job: Job, state: str, why: str) -> None:
        """Without the note, whoever depends on the job does not start. Only while
        :meth:`locked` is held."""
        ended = self.ended()
        ended[job.id] = {"state": state, "submitted": job.submitted, "why": why[:_WHY]}
        self._replace("ended.json", dict(list(ended.items())[-_ENDED_KEPT:]))
        with suppress(OSError):
            links = self.links()
            if links.pop(job.node, None) is not None:
                self.write_links(links)

    def links(self) -> dict[str, tuple[str, ...]]:
        """For each job those that block it from outside. Only while :meth:`locked` is held."""
        path = self.directory / "links.json"
        try:
            with path.open("rb") as file:
                data = json.loads(file.read(_LARGEST_LINKS))
            return {identifiers([each])[0]: _ids(found) for each, found in data.items()}
        except FileNotFoundError:
            return {}
        except (OSError, ValueError, AttributeError, RecursionError):
            raise LinksUnreadable(
                "links.json in the state directory of bcoord cannot be read, so it is not known "
                "which jobs block others; remove it if none does"
            ) from None

    def write_links(self, links: Mapping[str, tuple[str, ...]]) -> None:
        """Only while :meth:`locked` is held."""
        self._must_replace("links.json", links)

    def note_turn(self, thread: str) -> None:
        """Only while :meth:`locked` is held. Without the file, only a tie is judged worse."""
        latest = sorted({**self.turns(), thread: time.time()}.items(), key=lambda one: one[1])
        self._replace("turns.json", dict(latest[-_THREADS_KEPT:]))

    def pause(self, job_id: str, reason: str | None) -> None:
        """Marks a job that asks at its checkpoint. Its own process does not write meanwhile, as
        it only waits for the command. Only while :meth:`locked` is held."""
        job = next((job for job in self.jobs() if job.id == job_id), None)
        if job is None or job.state == "waiting":
            return
        changed = replace(job, state="paused" if reason else "running", why=reason or "")
        if changed != job:
            descriptor = _open(self._jobs / f"{job.id}.json")
            try:
                self.write(descriptor, changed)
            finally:
                os.close(descriptor)
