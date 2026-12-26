"""Which jobs there are. Each has a small file, and is alive as long as it holds the lock on it.

The kernel lets go of the lock when the process ends, however that happens. So no process ID has
to be judged, which would go wrong between containers.
"""

from __future__ import annotations

import fcntl
import json
import os
import time
import uuid
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from dataclasses import asdict, dataclass, fields, replace
from pathlib import Path
from typing import Final

__all__ = ["Entry", "Job", "Registry"]

_LARGEST: Final = 8192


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


def _parse(text: str) -> Job | None:
    try:
        data = json.loads(text)
        names = {f.name for f in fields(Job)}
        job = Job(**{key: value for key, value in data.items() if key in names})
    except (ValueError, TypeError, AttributeError):
        return None
    default = Job("", "", "")
    same = all(
        isinstance(
            getattr(job, f.name),
            (int, float) if f.name == "since" else type(getattr(default, f.name)),
        )
        for f in fields(Job)
    )
    return job if same else None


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

    def close(self) -> None:
        with self._registry.locked():
            self._path.unlink(missing_ok=True)
            os.close(self._descriptor)


class Registry:
    def __init__(self, directory: Path) -> None:
        self.directory = directory
        self._jobs = directory / "jobs"

    def _prepare(self) -> None:
        self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        self._jobs.mkdir(mode=0o700, exist_ok=True)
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
        flags = os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC
        descriptor = os.open(self.directory / "lock", flags, 0o600)
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX)
            yield
        finally:
            os.close(descriptor)

    @staticmethod
    def write(descriptor: int, job: Job) -> None:
        data = json.dumps(asdict(job)).encode()
        os.pwrite(descriptor, data, 0)
        os.ftruncate(descriptor, len(data))

    def add(self, job: Job) -> Entry:
        """Only while :meth:`locked` is held."""
        job = replace(job, id=uuid.uuid4().hex[:12], since=time.time())
        path = self._jobs / f"{job.id}.json"
        flags = os.O_RDWR | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC
        descriptor = os.open(path, flags, 0o600)
        fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        self.write(descriptor, job)
        return Entry(self, path, descriptor, job)

    def jobs(self) -> list[Job]:
        """All that are alive, the oldest first. Only while :meth:`locked` is held."""
        found = []
        for path in self._jobs.glob("*.json"):
            try:
                descriptor = os.open(path, os.O_RDWR | os.O_NOFOLLOW | os.O_CLOEXEC)
            except OSError:
                continue
            try:
                try:
                    fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    job = _parse(os.pread(descriptor, _LARGEST, 0).decode(errors="replace"))
                    if job is not None and job.id == path.stem:
                        found.append(job)
                else:
                    with suppress(FileNotFoundError):
                        path.unlink()
            finally:
                os.close(descriptor)
        return sorted(found, key=lambda job: (job.since, job.id))

    def pause(self, job_id: str, reason: str | None) -> None:
        """Marks a job that asks at its checkpoint. Its own process does not write meanwhile, as
        it only waits for the command. Only while :meth:`locked` is held."""
        job = next((job for job in self.jobs() if job.id == job_id), None)
        if job is None or job.state == "waiting":
            return
        changed = replace(job, state="paused" if reason else "running", why=reason or "")
        if changed != job:
            descriptor = os.open(self._jobs / f"{job.id}.json", os.O_RDWR | os.O_NOFOLLOW)
            try:
                self.write(descriptor, changed)
            finally:
                os.close(descriptor)
