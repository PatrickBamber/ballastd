"""``bcoord run``: waits for its turn, starts the command, and leaves the list when it ends."""

from __future__ import annotations

import os
import re
import shutil
import signal
import subprocess
import sys
import time
from collections.abc import Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass, replace
from pathlib import Path
from types import FrameType
from typing import Final

from ballastd_coord import filelock, harness, host, platforms, rules
from ballastd_coord.config import AUTO, Config, ConfigError, QueueSettings, load
from ballastd_coord.dependencies import DependencyError, Graph
from ballastd_coord.queuepolicy import DEFAULT_POLICY, POLICIES, Rules
from ballastd_coord.registry import Entry, Job, LinksUnreadable, Registry

__all__ = [
    "DEPENDENCY_FAILED",
    "GAVE_UP",
    "NOT_FOUND",
    "Request",
    "become",
    "checkpoint",
    "child",
    "execute",
    "policy_of",
    "ram_pool",
    "rules_of",
    "say",
    "thread_of",
]

GAVE_UP: Final = 75
DEPENDENCY_FAILED: Final = 76
NOT_FOUND: Final = 127
_REFUSED: Final = (4, 6)
_POLL_S: Final = 0.5
_REMIND_S: Final = 60.0


@dataclass(frozen=True, slots=True)
class Request:
    kind: str
    command: tuple[str, ...]
    memory_bytes: int = 0
    cpus: float | None = None
    label: str | None = None
    longest_wait_s: float | None = None
    thread: str = ""
    run_id: str = ""
    priority: int = 0
    estimate_s: float = 0.0
    tier: str = ""
    depends_on: tuple[str, ...] = ()
    blocks: tuple[str, ...] = ()
    allow_failed: bool = False
    """Whether a dependency that ended without success counts as done."""
    submitted: str = ""
    """The ID of the submitted job that this is for. Its dependencies were checked already."""


class _Barred(Exception):
    """The job may never start, and why."""


def policy_of(queue: QueueSettings, status: Mapping[str, object] | None) -> str:
    """The policy in force: that of the file, or with ``auto`` the one that ballastd says."""
    if queue.policy != AUTO:
        return queue.policy
    said = None if status is None else status.get("queue")
    name = said.get("policy") if isinstance(said, dict) else None
    return name if isinstance(name, str) and name in POLICIES else DEFAULT_POLICY


def rules_of(
    queue: QueueSettings, registry: Registry, status: Mapping[str, object] | None
) -> Rules:
    """The rules in force. While ballastd does not answer, what it last said to any job counts.
    Only while the registry is locked."""
    policy = policy_of(queue, status)
    if queue.policy == AUTO and status is None:
        policy = registry.policy() or policy
    return Rules(policy, queue.ageing_s, queue.backfill)


def thread_of(given: str | None, config: Config) -> str:
    """The agent thread that this runs for: the one that was named, else that of the caller."""
    return given or harness.resolve(config.jobs).identity.thread(os.environ)


def _begins() -> None:
    """Tells a supervisor that this process now becomes the command. What the command starts does
    not get that far, nor what was meant for ``ballast reserve`` alone."""
    path = os.environ.pop("BCOORD_COMMAND_PID", "")
    os.environ.pop("BALLAST_OWNER_COMMAND", None)
    if path:
        with suppress(OSError):
            Path(path).write_text(str(os.getpid()), encoding="ascii")


def say(text: str) -> None:
    print(f"bcoord: {text}", file=sys.stderr, flush=True)


class _Patience:
    """Says why it waits: at once, when the reason changes (not only its figures), and once a
    minute."""

    def __init__(self, longest_s: float) -> None:
        self._began = time.monotonic()
        self._longest_s = longest_s
        self._told = ""
        self._told_at = 0.0

    def wait(self, reason: str, *, counts: bool = True) -> bool:
        """``False`` once it took too long. The time does not begin while ``counts`` is false."""
        now = time.monotonic()
        if not counts:
            self._began = now
        left = self._longest_s - (now - self._began)
        if left <= 0:
            say(f"gave up after {now - self._began:.0f} s, nothing was started: {reason}")
            return False
        plain = re.sub(r"[\d.]+ [GM]iB", "", reason)
        if plain != self._told or now - self._told_at >= _REMIND_S:
            say(f"waits, for at most {left:.0f} s more: {reason}" if counts else f"waits: {reason}")
            self._told, self._told_at = plain, now
        time.sleep(min(_POLL_S, left))
        return True


def ram_pool(status: dict[str, object]) -> tuple[str, int] | None:
    """The pool of ballastd that ordinary programs use, and how much it would admit now: no
    more than the commit limit leaves, where ballastd enforces that."""
    commit = status.get("commit")
    bound = None
    if isinstance(commit, dict) and commit.get("enforced") is True:
        bound = commit.get("admissible_bytes")
    pools = status["pools"]
    for pool in pools if isinstance(pools, list) else ():
        if isinstance(pool, dict) and pool.get("kind") in ("unified", "ram"):
            room = pool.get("headroom_bytes")
            floor = pool.get("floor_bytes")
            if isinstance(room, int) and isinstance(floor, int):
                room -= floor
                if isinstance(bound, int):
                    room = min(room, bound)
                return str(pool.get("pool")), room
    return None


def largest(status: Mapping[str, object]) -> int | None:
    """The most that one job can ever have of the pool of :func:`ram_pool`, if that is known."""
    pools = status.get("pools")
    kinds = ("unified", "ram")
    pool = next(
        (p for p in pools if isinstance(p, dict) and p.get("kind") in kinds)
        if isinstance(pools, list)
        else iter(()),
        {},
    )
    found = [(pool.get("capacity_bytes"), pool.get("floor_bytes"))]
    commit = status.get("commit")
    if isinstance(commit, dict) and commit.get("enforced") is True:
        found.append((commit.get("limit_bytes"), commit.get("floor_bytes")))
    known = [
        most - floor for most, floor in found if isinstance(most, int) and isinstance(floor, int)
    ]
    return min(known, default=None)


def _ending(*names: str) -> list[int]:
    """The signals of these names that this system has."""
    return [number for name in names if (number := getattr(signal, name, None)) is not None]


class _Signals:
    """Passes a request to end on to the command. Ctrl+C reaches both by itself.

    On Windows the console sends Ctrl+C and Ctrl+Break to every process in it, so nothing is
    passed on."""

    def __init__(self) -> None:
        self.process: subprocess.Popen[bytes] | None = None
        self.own_group = False
        """Whether the command has a process group of its own, which Ctrl+C does not reach."""
        self.received: int | None = None
        self.starting = False
        names = ("SIGINT", "SIGBREAK") if filelock.on_windows() else ("SIGTERM", "SIGHUP", "SIGINT")
        self._before = {
            number: signal.signal(number, self._handle)
            for number in _ending(*names)
            if signal.getsignal(number) is not signal.SIG_IGN
        }

    def started(self, process: subprocess.Popen[bytes]) -> None:
        """Passes on what arrived while the command was being started."""
        self.process = process
        self.starting = False
        if self.received is not None:
            self._pass_on(process, self.received)

    def _pass_on(self, process: subprocess.Popen[bytes], number: int) -> None:
        if filelock.on_windows():
            return
        with suppress(ProcessLookupError):
            if sys.platform != "win32" and self.own_group and process.poll() is None:
                os.killpg(process.pid, number)
            else:
                process.send_signal(number)

    def _handle(self, number: int, _: FrameType | None) -> None:
        self.received = number
        if self.starting:
            return
        if self.process is None:
            raise KeyboardInterrupt
        if number != signal.SIGINT or self.own_group or not sys.stdin.isatty():
            self._pass_on(self.process, number)

    def restore(self) -> None:
        for number, handler in self._before.items():
            signal.signal(number, handler)


def _launch(
    argv: Sequence[str],
    environment: dict[str, str] | None,
    limiter: platforms.Limiter | None,
    signals: _Signals,
) -> int:
    """Starts a command and waits for it, in a process group of its own if it has a limiter."""
    signals.starting = True
    signals.own_group = limiter is not None
    process = subprocess.Popen(  # noqa: S603
        argv,
        env=environment,
        stdin=subprocess.DEVNULL if limiter and sys.stdin.isatty() else None,
        process_group=None if limiter is None else 0,
    )
    signals.started(process)
    return process.wait() if limiter is None else limiter.watch(process)


def _exit_code(code: int) -> int:
    return 128 - code if code < 0 else code


def become(command: Sequence[str]) -> int:
    """Turns into the command. On Windows ``exec`` would return to the caller of this process at
    once and lose the exit code, so there the command runs as a child and its code comes back."""
    if not filelock.on_windows():
        os.execvp(command[0], list(command))  # noqa: S606
    program = shutil.which(command[0]) or command[0]
    signals = _Signals()
    try:
        return _launch([program, *command[1:]], None, None, signals)
    except KeyboardInterrupt:
        return 128 + (signals.received or signal.SIGINT)
    finally:
        signals.restore()


class _Run:
    def __init__(self, request: Request, config: Config, registry: Registry) -> None:
        self.request = request
        self.config = config
        self.registry = registry
        self.weight = config.weights[request.kind]
        self.ballast = host.Ballast()
        self.platform = platforms.detect()
        self.signals = _Signals()
        self.noticed = False
        self.met: set[str] = set()
        self.ended = "failed"
        self.why = ""

    def execute(self) -> int:
        request = self.request
        name = request.label or os.path.basename(request.command[0])  # noqa: PTH119
        job = Job(
            id="",
            kind=request.kind,
            name=name[:60],
            memory_bytes=request.memory_bytes,
            pid=os.getpid(),
            parent=os.environ.get("BCOORD_JOB", ""),
            thread=request.thread,
            run_id=request.run_id,
            priority=request.priority,
            estimate_s=request.estimate_s,
            longest_s=self._longest_s,
            tier=request.tier,
            submitted=request.submitted,
        )
        try:
            with self.registry.locked():
                entry = self._enter(job)
            try:
                return self._wait_and_start(entry)
            except _Barred as exc:
                self.ended, self.why = "dependency_failed", str(exc)
                say(f"{exc}; nothing was started")
                return DEPENDENCY_FAILED
            except KeyboardInterrupt:
                self.ended = "cancelled"
                raise
            finally:
                entry.close(self.ended, self.why)
        except DependencyError as exc:
            say(f"{exc}; nothing was started")
            return 2
        except KeyboardInterrupt:
            return 128 + (self.signals.received or signal.SIGINT)
        finally:
            self.signals.restore()

    def _enter(self, job: Job) -> Entry:
        """Puts the job on the list, with its dependencies in the same step. A submitted job was
        checked when it was submitted, and what it blocks was written down then."""
        request = self.request
        if not (request.submitted or request.depends_on or request.blocks):
            return self.registry.add(job)
        try:
            graph = Graph(self.registry, self.config.jobs.grace_s)
        except LinksUnreadable:
            if not request.submitted:
                raise
            return self.registry.add(
                replace(job, depends_on=request.depends_on, blocks=request.blocks)
            )
        if request.submitted:
            depends_on = tuple(map(graph.canonical, request.depends_on))
            blocks = tuple(map(graph.canonical, request.blocks))
        else:
            depends_on, blocks = graph.check(request.depends_on, request.blocks, parent=job.parent)
        job = replace(job, depends_on=depends_on, blocks=blocks)
        entry = self.registry.add(replace(job, blocked_on=graph.needed(job)))
        if blocks and not request.submitted:
            try:
                graph.link(entry.job.id, blocks)
            except BaseException:
                entry.leave()
                raise
        return entry

    def _look(self, entry: Entry) -> tuple[Graph | None, str | None]:
        """All jobs, and why this one waits for others that it depends on, or ``None``.
        :class:`_Barred` if one of them failed. Only while the registry is locked."""
        try:
            graph = Graph(self.registry, self.config.jobs.grace_s)
        except LinksUnreadable as exc:
            entry.update(state="waiting", why=str(exc))
            return None, str(exc)
        pending, problem = graph.verdict(
            graph.needed(entry.job), self.met, allow_failed=self.request.allow_failed
        )
        if problem:
            raise _Barred(problem)
        graph.settle(entry.job, self.met)
        reason = f"it depends on {graph.names(pending)}" if pending else None
        if pending and (pending != entry.job.blocked_on or reason != entry.job.why):
            entry.update(state="waiting", why=reason, blocked_on=pending, ready_at=0.0)
        elif not pending and entry.job.blocked_on:
            entry.update(blocked_on=(), ready_at=time.time(), why="")
            graph.refresh()
        return graph, reason

    def _wait_and_start(self, entry: Entry) -> int:
        patience = _Patience(self._longest_s)
        while True:
            reason, pool = self._reason(entry)
            if reason is None:
                code = self._start(entry, pool)
                if code is not None:
                    self.ended = "succeeded" if code == 0 else "failed"
                    if self.signals.received is not None:
                        self.ended = "cancelled"
                    return code
                reason = "ballastd refused the memory just now"
                with self.registry.locked():
                    entry.update(state="waiting", why=reason)
            counts = not entry.job.blocked_on or self.request.longest_wait_s is not None
            if not patience.wait(reason, counts=counts):
                self.ended = "gave_up"
                return GAVE_UP

    @property
    def _longest_s(self) -> float:
        longest = self.request.longest_wait_s
        return self.config.longest_wait_s if longest is None else longest

    def _rules(
        self, status: Mapping[str, object] | None, graph: Graph
    ) -> tuple[Rules, rules.Places | None]:
        """The rules, and the critical-path order if that is in force: it replaces the policy.

        Never from the memory of this process: jobs with different ideas of the order would
        wait for each other. With a file that cannot be read there is no order. Only while the
        registry is locked."""
        try:
            queue = load().queue
        except ConfigError:
            return Rules(), None
        found = rules_of(queue, self.registry, status)
        if queue.policy == AUTO and status is not None:
            self.registry.note_policy(found.policy)
        return graph.order(queue, found, time.time())

    def _begun(self) -> frozenset[str]:
        """The jobs whose command has begun, so whose memory is held."""
        return frozenset(path.name for path in self.registry.directory.glob("started-*"))

    def _reason(self, entry: Entry) -> tuple[str | None, str | None]:
        """Decides, and takes the turn in the same step."""
        if entry.job.blocked_on:
            with self.registry.locked():
                _, blocked = self._look(entry)
            if blocked is not None:
                return blocked, None
        pool = problem = None
        room = 0
        begun = self._begun()
        status = self.ballast.status() if self.request.memory_bytes else None
        if status is not None:
            found = ram_pool(status)
            if found is None:
                return "ballastd cannot measure the memory now", None
            pool, room = found
            problem = self._read().problem
        with self.registry.locked():
            graph, blocked = self._look(entry)
            if graph is None or blocked is not None:
                return blocked, pool
            jobs = graph.jobs
            queue, places = self._rules(status, graph)
            reason = rules.turn_reason(jobs, entry.job, places)
            if reason is None and self.request.memory_bytes:
                memory = self._read() if pool is None else None
                if pool is not None:
                    room -= rules.unknown_to_ballastd(jobs, entry.job, host.used_below)
                if POLICIES[queue.policy].holds_back:
                    room -= rules.promised(
                        jobs, entry.job, lambda job: self._marker(job).name in begun
                    )

                def why(job: Job) -> str | None:
                    if memory is None:
                        return problem or self._beyond(job.memory_bytes, room)
                    return self._memory(jobs, job, memory)

                turns = self.registry.turns() if POLICIES[queue.policy].uses_shares else {}
                reason = rules.queue_reason(
                    jobs,
                    entry.job,
                    queue,
                    turns=turns,
                    now=time.time(),
                    fits=lambda job: why(job) is None,
                    largest=None if status is None else largest(status),
                    places=places,
                ) or why(entry.job)
                if reason is None:
                    self.registry.note_turn(self.request.thread)
            if reason != entry.job.why or reason is None:
                state = "waiting" if reason else "running"
                entry.update(state=state, why=reason or "", held_by_ballastd=pool is not None)
        return reason, pool

    def _read(self) -> platforms.Memory:
        """What the platform says, with its notice passed on once."""
        memory = self.platform.memory()
        if memory.notice is not None and not self.noticed:
            say(memory.notice)
            self.noticed = True
        return memory

    def _marker(self, job: Job) -> Path:
        """Exists while the command of the job runs, so after its memory is held."""
        return self.registry.directory / f"started-{job.id}"

    def _memory(self, jobs: Sequence[Job], mine: Job, memory: platforms.Memory) -> str | None:
        """What the system says about the memory, without ballastd."""
        if memory.problem is not None:
            return memory.problem
        if memory.available is None:
            return "the free memory cannot be read here, so nothing with --mem starts"
        headroom = self.config.headroom_bytes
        return rules.memory_reason(jobs, mine, memory.available, headroom, host.used_below)

    @staticmethod
    def _beyond(needed: int, room: int) -> str | None:
        if needed <= room:
            return None
        has = rules.human(max(0, room))
        return f"it needs {rules.human(needed)}, but ballastd has room for {has}"

    def _start(self, entry: Entry, pool: str | None) -> int | None:
        """The exit code, or ``None`` if ballastd refused before the command began."""
        request = self.request
        if request.cpus is not None and not self.platform.limits:
            try:
                self.platform.prefix(self.weight, request.cpus)
            except OSError as exc:
                say(f"{exc}; nothing was started")
                return 2
        marker = self._marker(entry.job)
        weight, cpus = "-", "-"
        if pool is not None:
            weight = str(self.weight)
            cpus = "-" if request.cpus is None else str(request.cpus)
        treatment = self.platform.treatment(request.kind, self.config)
        inner = [sys.executable, "-P", "-m", "ballastd_coord", "_child", str(marker)]
        inner += [self.platform.name, treatment, weight, cpus, *request.command]
        limiter = None
        if pool is None:
            limiter = None if request.cpus is None else self.platform.limiter(request.cpus)
            try:
                argv = [*self.platform.prefix(self.weight, request.cpus), *inner]
            except OSError as exc:
                say(f"{exc}; nothing was started")
                return 2
        else:
            argv = self.ballast.reserve(request.memory_bytes, entry.job.name, inner)
            argv[2:2] = ["--pool", pool]
        program = Path(request.command[0]).name
        claims = {
            "BALLAST_OWNER_THREAD": request.thread,
            "BALLAST_OWNER_RUN": request.run_id,
            "BALLAST_OWNER_COMMAND": program if pool is not None else "",
        }
        environment = {**os.environ, "BCOORD_JOB": entry.job.id}
        environment |= {name: value for name, value in claims.items() if value}
        try:
            code = _launch(argv, environment, limiter, self.signals)
            refused = pool is not None and not marker.exists() and code in _REFUSED
            if self.signals.received is None and refused:
                self.signals.process = None
                return None
            return _exit_code(code)
        finally:
            marker.unlink(missing_ok=True)


def _held(request: Request, registry: Registry) -> bool:
    """Whether another job was declared to come before this submitted one."""
    if not request.submitted:
        return False
    with registry.locked():
        return request.submitted in registry.links()


def execute(request: Request, config: Config, registry: Registry) -> int:
    if shutil.which(request.command[0]) is None:
        say(f"command not found: {request.command[0]}")
        return NOT_FOUND
    if not config.enabled and (request.depends_on or request.blocks or _held(request, registry)):
        say("off, so nobody looks after dependencies; nothing was started: run `bcoord enable`")
        return 2
    if not config.enabled:
        say("off, so the command runs as it is; `bcoord enable` turns it on")
        _begins()
        return become(request.command)
    return _Run(request, config, registry).execute()


def child(arguments: Sequence[str]) -> int:
    """Runs in place of the command: takes its priority, and becomes it. ``-`` as the weight
    means that its scope already has it; otherwise ``ballast reserve`` made the scope. A limit that
    has to be kept from outside is kept here then, so that it never pauses ``ballast reserve``."""
    marker, name, treatment, weight, cpus, *command = arguments
    Path(marker).touch(mode=0o600)
    platform = platforms.named(name)
    limit = None if cpus == "-" else float(cpus)
    if weight != "-" and not platform.adopt(int(weight), limit):
        say("the limit of --cpus could not be set; nothing was started")
        return 2
    limiter = None if limit is None else platform.limiter(limit)
    if limiter is not None:
        inner = [sys.executable, "-P", "-m", "ballastd_coord", "_child", marker, name, treatment]
        signals = _Signals()
        try:
            return _exit_code(_launch([*inner, "-", "-", *command], None, limiter, signals))
        except KeyboardInterrupt:
            return 128 + (signals.received or signal.SIGINT)
        finally:
            signals.restore()
    command = platform.become(treatment, command)
    _begins()
    try:
        return become(command)
    except OSError as exc:
        say(f"{command[0]} cannot be started: {exc.strerror}")
        return 126


def checkpoint(registry: Registry) -> int:
    """Called by a batch job between two pieces of work: returns when no benchmark needs quiet."""
    job_id = os.environ.get("BCOORD_JOB", "")
    if not job_id:
        return 0
    told = ""
    for number in _ending("SIGTERM", "SIGHUP", "SIGBREAK"):
        signal.signal(number, lambda received, _: sys.exit(128 + received))
    try:
        while True:
            with registry.locked():
                reason = rules.must_pause(registry.jobs(), job_id)
                registry.pause(job_id, reason)
            if reason is None:
                return 0
            if reason != told:
                say(f"pauses: {reason}")
                told = reason
            time.sleep(_POLL_S)
    except KeyboardInterrupt:
        return 128 + signal.SIGINT
    finally:
        with registry.locked():
            registry.pause(job_id, None)
