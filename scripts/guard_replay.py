#!/usr/bin/env python3
"""Replay a made-up memory incident on a 16 GiB Mac, with a virtual clock.

``--baseline`` is what ``main`` does without the memory guard: the timeline goes into a real
orchestrator with the :class:`~ballastd.orchestrator.host_guard.HostGuard`, wired and set as
``macos_components`` and the defaults of ``[advanced]`` do it, with a fake driver in place of
the process driver. ``HostGuard`` gates declared admissions only. Nothing in the incident was
declared, so it is never asked, nothing is stopped and the test runs go on until the panic.
The column ``refuse`` tells what it would have answered a declared request at that moment.

``--scenario`` runs the real ``GuardEngine`` over a synthetic host with a virtual clock:

* ``defaults``: the runs are started as they were, and the settings are the defaults, which
  only lower the priority of test runs. That frees no memory and stops no growth.
* ``guarded``: the same runs ask for a ticket first, as ``ballast-guard`` does.
* ``pause``: as ``defaults`` with ``unmanaged_action=pause``.

``--table`` puts all four next to each other. The loop is closed: a paused process does not
grow and does no work, and a launch that waits does not start. The synthetic host has no
process sessions: the workers that start a session of their own are told apart only by the
timeline, and the guard holds a tree together by parent links.

The memory model is deliberately small. ``footprint`` is the base of the system plus what
every process holds. Its constants are in the ``model`` part of the timeline file:

* up to ``compress_from_mib`` (three quarters of RAM) available RAM is what is left over and
  the compressor is empty;
* beyond it available RAM falls in a straight line to ``least_available_mib``, the 14 MiB that
  were free in the incident, and the compressor's segments fill in a straight line;
* at ``panic_footprint_mib`` the segments are at 100% and the Mac panics. It is the base plus
  18.0 GiB of heavy work, a little below the 18.3 GiB recorded, as that sum was taken once the
  Mac had already stopped working;
* swap begins at ``swap_from_mib`` and reaches 12 GiB (the 12 swap files) at the panic;
* free disk space stays at 23 GiB, so it never helps the guard;
* no pressure level of the kernel is made up, which could only make the guard act earlier;
* pausing, lowering or compressing never takes memory off the footprint;
* Ollama unloads its idle model at ``model_unload_s``, five minutes after it was loaded, its
  default. ``--model-stays`` keeps it, as for a model that is in use.
"""

from __future__ import annotations

import argparse
import asyncio
import itertools
import json
import logging
import subprocess
import sys
import tempfile
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, NamedTuple

ROOT = Path(__file__).resolve().parents[1]

TIMELINE = ROOT / "tests" / "data" / "guard" / "mac-incident.json"
SCENARIOS = ("defaults", "guarded", "pause")
MIB = 2**20
GIB = 2**30
PAGE = 16384
BOOT = "6F1C2C1E-0000-4000-8000-0000000000AB"
STEP_S = 0.5


def load(path: Path = TIMELINE) -> dict[str, Any]:
    found: dict[str, Any] = json.loads(path.read_text(encoding="utf-8"))
    return found


@dataclass(frozen=True)
class Memory:
    footprint: int
    available: int
    compressor_percent: float
    swap_used: int

    @property
    def panic(self) -> bool:
        return self.compressor_percent >= 100


def memory_at(timeline: dict[str, Any], footprint: int) -> Memory:
    total = timeline["total_mib"] * MIB
    start = timeline["compress_from_mib"] * MIB
    panic = timeline["panic_footprint_mib"] * MIB
    least = timeline["least_available_mib"] * MIB
    swap_from = timeline["swap_from_mib"] * MIB
    share = min(1.0, max(0.0, (footprint - start) / (panic - start)))
    if footprint <= start:
        available = total - footprint
    else:
        available = int((total - start) - share * (total - start - least))
    swapped = min(1.0, max(0.0, (footprint - swap_from) / (panic - swap_from)))
    return Memory(
        footprint,
        max(least, available),
        round(100 * share, 1),
        int(swapped * timeline["swap_at_panic_mib"] * MIB),
    )


def held(process: dict[str, Any], age_s: float) -> int:
    """What a process holds ``age_s`` after its start, if nothing stops it growing."""
    points = process["memory_mib"]
    value = points[0][1]
    for (at, low), (until, high) in itertools.pairwise(points):
        if age_s >= at:
            value = low + (high - low) * min(1.0, (age_s - at) / (until - at))
    return int(value * MIB)


def everything(timeline: dict[str, Any]) -> list[tuple[str, dict[str, Any]]]:
    found = [(each["name"], each) for each in timeline["processes"]]
    for run in timeline["runs"]:
        processes = [run["shell"], run["controller"], *run["workers"]]
        if "launcher" in run:
            processes.append(run["launcher"])
        found += [(run["name"], each) for each in processes]
    return found


class MacTools:
    """``vm_stat``, ``ps`` and ``sysctlbyname`` of the made-up Mac."""

    def __init__(self, timeline: dict[str, Any]) -> None:
        self.total = timeline["total_mib"] * MIB
        self.disk = timeline["swap_disk_free_mib"] * MIB
        self.now = memory_at(timeline, timeline["base_mib"] * MIB)

    def __call__(self, argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        if argv[0] != "/usr/bin/vm_stat":
            return subprocess.CompletedProcess(argv, 0, "1 0 1 1024 launchd\n", "")
        rows = {
            "Pages free": self.now.available // PAGE,
            "Pages inactive": 0,
            "Pages speculative": 0,
            "Pages purgeable": 0,
            "Pages occupied by compressor": 0,
            "File-backed pages": self.now.available // PAGE,
            "Swapins": 0,
            "Swapouts": self.now.swap_used // PAGE,
        }
        body = "".join(f"{name}: {value}.\n" for name, value in rows.items())
        header = f"Mach Virtual Memory Statistics: (page size of {PAGE} bytes)\n"
        return subprocess.CompletedProcess(argv, 0, header + body, "")

    def integer(self, name: str) -> int | None:
        return {
            "hw.memsize": self.total,
            "vm.pagesize": PAGE,
            "kern.memorystatus_vm_pressure_level": 1,
            "kern.memorystatus_level": 100 * self.now.available // self.total,
            "vm.compressor.segment.total": round(self.now.compressor_percent * 10),
            "vm.compressor.segment.limit": 1000,
            "vm.compressor.swapper.swapfile_cnt": self.now.swap_used // GIB,
            "vm.compressor.swapper.swapouts_total": self.now.swap_used // PAGE,
        }.get(name)

    def text(self, name: str) -> str | None:
        return BOOT if name == "kern.bootsessionuuid" else None

    def swap_usage(self) -> tuple[int, int] | None:
        return self.now.swap_used, self.now.swap_used


class Volume(NamedTuple):
    total: int
    free: int


def baseline_footprint(timeline: dict[str, Any], at_s: float) -> int:
    total: int = timeline["base_mib"] * MIB
    runs = {run["name"]: run for run in timeline["runs"]}
    for name, process in everything(timeline):
        age = at_s - process["start_s"]
        if age < 0 or at_s >= process.get("exits_s", at_s + 1):
            continue
        if process.get("unloads") and at_s >= timeline["model_unload_s"]:
            continue
        if name in runs:
            run = runs[name]
            if at_s >= run["start_s"] + run["work_worker_s"] / len(run["workers"]):
                continue
        total += held(process, age)
    return total


def _mib(amount: int | None) -> int | None:
    return None if amount is None else amount // MIB


async def _baseline(timeline: dict[str, Any], state_dir: Path) -> dict[str, Any]:
    from ballastd.advancedsettings import AdvancedSettings
    from ballastd.drivers.fake import FakeDriver
    from ballastd.ledger import ChargeLedger
    from ballastd.orchestrator import Orchestrator, ProbeSweepSource
    from ballastd.orchestrator.attribution import HostAttributor
    from ballastd.orchestrator.host_guard import HostGuard, HostVerdict
    from ballastd.probes import MacosUnifiedMemoryProbe, ProcessGroupProbe
    from ballastd.probes.macos_pressure import MacosPressureProbe
    from ballastd.probes.programs import ProgramList
    from ballastd.store import DB_FILENAME, StateStore
    from ballastd.topology import Topology

    decided: list[str] = []

    class Decided(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            decided.append(record.getMessage())

    audit = logging.getLogger("ballastd.audit")
    heard, level = Decided(), audit.level
    audit.addHandler(heard)
    audit.setLevel(logging.INFO)
    tools = MacTools(timeline)

    now = [1]
    pressure = MacosPressureProbe(
        tools,
        sysctl=tools,
        disk=lambda _: Volume(tools.disk, tools.disk),
        listdir=lambda _: [],
    )
    host_guard = HostGuard(pressure, ProgramList(tools), AdvancedSettings(), clock=lambda: now[0])
    asked: list[HostVerdict] = []
    host_guard.on_admission = asked.append
    groups = ProcessGroupProbe(MacosUnifiedMemoryProbe(tools, tools), runner=tools)
    topology = Topology.unified(capacity_bytes=tools.total, floor_bytes=2 * GIB)
    boot = groups.host.read_boot_id()
    store = StateStore.create(state_dir / DB_FILENAME)
    orchestrator = Orchestrator(
        store=store,
        ledger=ChargeLedger(topology),
        driver=FakeDriver(boot_id=boot, exit_on_stop=True, unknown_is_gone=True),
        sweeper=ProbeSweepSource(
            topology,
            groups.host,
            groups,
            targets=groups,
            targets_share_pages=True,
            trees=groups,
            swap=groups.host,
        ),
        cgroups=groups,
        specs=(),
        guard=host_guard,
        boot_id=boot,
        attributor=HostAttributor(groups),
        clock=lambda: now[0],
    )
    samples: list[dict[str, Any]] = []
    panic_at: float | None = None
    peak = 0
    lowest = tools.total
    at = 0.0
    try:
        while at <= timeline["end_s"] and panic_at is None:
            tools.now = memory_at(timeline, baseline_footprint(timeline, at))
            peak = max(peak, tools.now.footprint)
            lowest = min(lowest, tools.now.available)
            if tools.now.panic:
                panic_at = at
            if at % 5 == 0 or panic_at is not None:
                now[0] = int((at + 1) * 1_000_000_000)
                await orchestrator.sweep()
                seen = groups.host.read_meminfo()
                status = orchestrator.status()
                verdict = host_guard.check(details=False)
                samples.append(
                    {
                        "at_s": at,
                        "available_mib": _mib(seen.mem_available),
                        "swap_mib": (seen.swap_total - seen.swap_free) // MIB,
                        "compressor_percent": tools.now.compressor_percent,
                        "headroom_mib": _mib(status.headroom["unified"].headroom),
                        "workloads": len(status.workloads),
                        "reservations": len(store.list_reservations()),
                        "would_refuse": verdict.refusing,
                        "refusal": verdict.reason if verdict.refusing else None,
                        "actions": [*decided, *sorted(status.stopping | status.inflight)],
                    }
                )
            at += STEP_S
    finally:
        store.close()
        audit.removeHandler(heard)
        audit.setLevel(level)
    return {
        "scenario": "baseline",
        "guard_settings": "HostGuard: macos_guard on, heavy_watch and heavy_enforce off",
        "asked_admissions": len(asked),
        "first_refusal_s": next((s["at_s"] for s in samples if s["would_refuse"]), None),
        "first_action_s": None,
        "first_level_s": {},
        "runs": [{"name": run["name"], "outcome": "lost"} for run in timeline["runs"]],
        "panic": panic_at is not None,
        "panic_at_s": panic_at,
        "peak_footprint_mib": peak // MIB,
        "lowest_available_mib": lowest // MIB,
        "peak_compressor_percent": max(s["compressor_percent"] for s in samples),
        "peak_swap_mib": max(s["swap_mib"] for s in samples),
        "samples": samples,
    }


def baseline(timeline: dict[str, Any]) -> dict[str, Any]:
    with tempfile.TemporaryDirectory() as directory:
        return asyncio.run(_baseline(timeline, Path(directory)))


class _Run:
    def __init__(self, data: dict[str, Any], number: int) -> None:
        self.data = data
        self.name: str = data["name"]
        self.waiter = f"{number:016x}"
        self.state = "not yet"
        self.ticket: str | None = None
        self.workers = 0
        self.worker_keys: list[Any] = []
        self.keys: list[Any] = []
        self.done_work = 0.0
        self.paused_s = 0.0
        self.asked_s: float | None = None
        self.started_s: float | None = None
        self.finished_s: float | None = None


def scenario(name: str, timeline: dict[str, Any], *, model_stays: bool = False) -> dict[str, Any]:
    with tempfile.TemporaryDirectory() as directory:
        return _scenario(name, timeline, Path(directory), model_stays)


def _scenario(
    name: str, timeline: dict[str, Any], state_dir: Path, model_stays: bool
) -> dict[str, Any]:
    from ballastd.guard.engine import GuardEngine
    from ballastd.guard.model import Effect, HostReading, Level, ProcessKey, TreeKind
    from ballastd.guard.settings import GuardSettings
    from ballastd.guard.synthetic import Point, SyntheticGuardHost
    from ballastd.guard.wire import TicketRenewal, TicketRequest

    class Mac(SyntheticGuardHost):
        def memory(self) -> Memory:
            return memory_at(timeline, self.base + sum(row.memory for row in self.read()))

        def point(self) -> Point:
            now = self.memory()
            return Point(self.now_s, now.footprint - self.base, now.available, 0, now.swap_used, 0)

        def read_host(self) -> HostReading:
            now = self.memory()
            return HostReading(
                at_ns=self.clock(),
                total=self.total,
                available=now.available,
                swap_used=now.swap_used,
                swap_disk_free=timeline["swap_disk_free_mib"] * MIB,
                compressor_percent=now.compressor_percent,
            )

    settings = GuardSettings()
    if name == "pause":
        settings = GuardSettings(unmanaged_action=Effect(name))
    guarded = name == "guarded"
    mac = Mac(total=timeline["total_mib"] * MIB, base=timeline["base_mib"] * MIB)
    labels: dict[int, str] = {}
    keys: dict[int, ProcessKey] = {}

    def spawn(label: str, data: dict[str, Any], parent: ProcessKey | int) -> ProcessKey:
        points = data["memory_mib"]
        first, last = points[0], points[-1]
        growth = 0.0
        if len(points) > 1:
            growth = (last[1] - first[1]) * MIB / (last[0] - first[0])
        key = mac.spawn(
            data["name"],
            argv=tuple(data["argv"]),
            parent=parent,
            memory=first[1] * MIB,
            growth=growth,
            limit=last[1] * MIB if growth else None,
        )
        labels[key.pid] = label
        keys[data["pid"]] = key
        return key

    later: list[tuple[float, dict[str, Any]]] = []
    for data in timeline["processes"]:
        later.append((data["start_s"], data))
    exits: list[tuple[float, ProcessKey]] = []
    runs = [_Run(data, number) for number, data in enumerate(timeline["runs"], 1)]
    engine = GuardEngine(mac.host, settings, state_dir, clock=mac.clock)
    engine.recover()

    decisions: list[list[Any]] = []
    levels: dict[str, float] = {}
    trees: dict[str, dict[str, Any]] = {}
    samples: list[dict[str, Any]] = []
    calls_seen = 0
    panic_at: float | None = None
    peak = 0
    lowest = mac.total
    top_compressor = 0.0
    top_swap = 0
    next_step = 0.0
    at = 0.0

    def start(run: _Run, workers: int) -> None:
        data = run.data
        run.state, run.started_s, run.workers = "running", at, workers
        shell = spawn(run.name, data["shell"], keys[data["shell"]["parent"]])
        controller = spawn(run.name, data["controller"], shell)
        run.keys = [controller, shell]
        for worker in data["workers"][:workers]:
            parent = controller
            if worker["parent"] != data["controller"]["pid"]:
                launcher = spawn(run.name, data["launcher"], controller)
                exits.append((at + data["launcher"]["exits_s"] - data["start_s"], launcher))
                run.keys.append(launcher)
                parent = launcher
            run.worker_keys.append(spawn(run.name, worker, parent))
        if run.ticket is not None:
            engine.renew(
                run.ticket, TicketRenewal(pid=controller.pid, pid_start=controller.started)
            )

    held_back: list[list[Any]] = []

    def finish(run: _Run, state: str) -> None:
        run.state, run.finished_s = state, at
        for key in (*run.worker_keys, *run.keys):
            mac.exit(key)
        if run.ticket is not None:
            engine.end(run.ticket)

    while at <= timeline["end_s"]:
        for start_s, data in list(later):
            if at >= start_s:
                later.remove((start_s, data))
                parent = data["parent"]
                spawn(data["name"], data, keys.get(parent, parent))
        for data in timeline["processes"]:
            key = keys.get(data["pid"])
            if (
                data.get("unloads")
                and not model_stays
                and at >= timeline["model_unload_s"]
                and key is not None
                and mac.alive(key)
            ):
                mac.exit(key)
        for due, key in list(exits):
            if at >= due:
                exits.remove((due, key))
                mac.exit(key)
        for run in runs:
            if run.state == "not yet" and at >= run.data["start_s"]:
                if guarded:
                    run.state, run.asked_s = "waiting", at
                else:
                    start(run, len(run.data["workers"]))
            if run.state == "waiting" and at % 1 == 0:
                answer = engine.request(
                    TicketRequest(
                        waiter=run.waiter,
                        program="python",
                        kind=TreeKind.TEST_RUNNER,
                        workers=len(run.data["workers"]),
                    )
                )
                if answer.admitted and answer.ticket is not None:
                    run.ticket = answer.ticket.ticket_id
                    start(run, answer.ticket.workers or len(run.data["workers"]))
                    decisions.append([at, "start", run.name])
                elif not any(each[1:] == ["wait", run.name] for each in held_back):
                    held_back.append([at, "wait", run.name])
                    decisions.append([at, "wait", run.name])
            if run.state == "running" and run.ticket is not None and at % 10 == 0:
                engine.renew(run.ticket, TicketRenewal())

        if at >= next_step:
            engine.step()
            next_step = at + settings.interval_s
            if engine.state.level > Level.NORMAL:
                levels.setdefault("warning", at)
            if engine.state.level is Level.CRITICAL:
                levels.setdefault("critical", at)
            for tree in engine.status().trees:
                label = labels.get(tree.pid, tree.name)
                known = trees.setdefault(
                    label,
                    {"name": label, "kind": tree.kind.value, "processes": 0, "guarded": False},
                )
                known["processes"] = max(known["processes"], tree.processes)
                known["guarded"] = known["guarded"] or tree.guarded

        for call in mac.calls[calls_seen:]:
            entry = [round(at, 1), call.action, labels[call.key.pid]]
            if entry not in decisions:
                decisions.append(entry)
        calls_seen = len(mac.calls)

        now = mac.memory()
        peak = max(peak, now.footprint)
        lowest = min(lowest, now.available)
        top_compressor = max(top_compressor, now.compressor_percent)
        top_swap = max(top_swap, now.swap_used)
        if at % 10 == 0 or now.panic:
            samples.append(
                {
                    "at_s": at,
                    "level": engine.state.level.name.lower(),
                    "footprint_mib": now.footprint // MIB,
                    "available_mib": now.available // MIB,
                    "compressor_percent": now.compressor_percent,
                    "swap_mib": now.swap_used // MIB,
                    "running": sum(run.state == "running" for run in runs),
                    "waiting": sum(run.state == "waiting" for run in runs),
                }
            )
        if now.panic:
            panic_at = at
            break
        if all(run.state in ("finished", "stopped") for run in runs):
            break

        stopped = mac.paused()
        for run in runs:
            if run.state != "running":
                continue
            if not mac.alive(run.keys[0]):
                finish(run, "stopped")
                continue
            alive = [key for key in run.worker_keys if mac.alive(key)]
            working = [key for key in alive if key not in stopped]
            run.done_work += STEP_S * len(working)
            if len(working) < len(alive):
                run.paused_s += STEP_S
            if run.done_work >= run.data["work_worker_s"]:
                finish(run, "finished")
        mac.advance(STEP_S)
        at += STEP_S

    orphan = _orphan(runs, mac.calls)
    paused_before_close = sorted({labels[key.pid] for key in mac.paused()})
    engine.close()
    mine = {run.name for run in runs}
    return {
        "scenario": name,
        "panic": panic_at is not None,
        "panic_at_s": panic_at,
        "first_level_s": levels,
        "first_action_s": decisions[0][0] if decisions else None,
        "asked_admissions": 0 if not guarded else len(runs),
        "decisions": decisions,
        "peak_footprint_mib": peak // MIB,
        "lowest_available_mib": lowest // MIB,
        "peak_compressor_percent": top_compressor,
        "peak_swap_mib": top_swap // MIB,
        "runs": [
            {
                "name": run.name,
                "outcome": run.state,
                "workers": run.workers,
                "asked_s": run.asked_s,
                "started_s": run.started_s,
                "finished_s": run.finished_s,
                "paused_s": run.paused_s,
            }
            for run in runs
        ],
        "trees": sorted(trees.values(), key=lambda each: str(each["name"])),
        "orphaned_worker": orphan,
        "touched_others": sorted({d[2] for d in decisions if d[2] not in mine}),
        "paused_at_end": paused_before_close,
        "paused_after_close": sorted({labels[key.pid] for key in mac.paused()}),
        "end_s": at,
        "samples": samples,
    }


def _orphan(runs: Sequence[_Run], calls: Sequence[Any]) -> list[str]:
    """What was done to the workers whose parent exited."""
    keys = [
        key
        for run in runs
        for worker, key in zip(run.data["workers"], run.worker_keys, strict=False)
        if worker["parent"] != run.data["controller"]["pid"]
    ]
    return list(dict.fromkeys(call.action for call in calls if call.key in keys))


def _table(rows: Sequence[dict[str, Any]], columns: Sequence[str]) -> str:
    widths = [max(len(column), *(len(str(row[column])) for row in rows)) for column in columns]
    lines = ["  ".join(c.rjust(w) for c, w in zip(columns, widths, strict=True))]
    lines += [
        "  ".join(str(row[c]).rjust(w) for c, w in zip(columns, widths, strict=True))
        for row in rows
    ]
    return "\n".join(lines)


def _panic(result: dict[str, Any]) -> str:
    if result["panic"]:
        return f"YES, at {result['panic_at_s']:g} s (compressor segments 100%): the Mac is gone"
    return "no"


def _summary(result: dict[str, Any]) -> str:
    return (
        f"panic: {_panic(result)}\n"
        f"highest footprint {result['peak_footprint_mib']} MiB, lowest available "
        f"{result['lowest_available_mib']} MiB, highest compressor "
        f"{result['peak_compressor_percent']}%, highest swap {result['peak_swap_mib']} MiB"
    )


def show(result: dict[str, Any]) -> str:
    name = result["scenario"]
    if name == "baseline":
        columns = (
            "at_s",
            "available_mib",
            "swap_mib",
            "compressor_percent",
            "headroom_mib",
            "workloads",
            "reservations",
            "would_refuse",
        )
        first = result["first_refusal_s"]
        return "\n".join(
            (
                "== baseline: what main does without the memory guard ==",
                result["guard_settings"],
                _table(result["samples"], columns),
                f"admissions ballastd was asked for: {result['asked_admissions']}; "
                "actions on processes: none",
                "a declared request would be refused from "
                f"{'never' if first is None else f'{first:g} s'} on; the undeclared runs are "
                "not stopped by that and go on to the panic",
                _summary(result),
            )
        )
    levels = result["first_level_s"]
    rows: list[dict[str, Any]] = []
    for sample in result["samples"]:
        state = (sample["level"], sample["running"], sample["waiting"])
        changed = not rows or state != (rows[-1]["level"], rows[-1]["running"], rows[-1]["waiting"])
        if changed or sample["at_s"] % 60 == 0 or sample is result["samples"][-1]:
            rows.append(sample)
    lines = [
        f"== scenario {name} ==",
        _table(
            rows,
            (
                "at_s",
                "level",
                "footprint_mib",
                "available_mib",
                "compressor_percent",
                "swap_mib",
                "running",
                "waiting",
            ),
        ),
        "decisions:",
        *(f"  {at:>7g} s  {action:<9} {label}" for at, action, label in result["decisions"]),
        _table(
            result["runs"],
            ("name", "outcome", "workers", "asked_s", "started_s", "finished_s", "paused_s"),
        ),
        "worker whose parent exited: "
        f"{', '.join(result['orphaned_worker']) or 'nothing was done to it'}",
        "trees the guard saw:",
        _table(result["trees"], ("name", "kind", "processes", "guarded")),
        f"first warning at {levels.get('warning', 'never')} s, first critical at "
        f"{levels.get('critical', 'never')} s, first action at {result['first_action_s']} s",
        _summary(result),
        f"acted on anything but the test runs: {', '.join(result['touched_others']) or 'no'}",
        f"left paused at the end: {', '.join(result['paused_at_end']) or 'nothing'}; "
        f"after close: {', '.join(result['paused_after_close']) or 'nothing'}",
    ]
    if name == "defaults" and result["panic"]:
        lines.append(
            "THE DEFAULTS DO NOT PREVENT THIS PANIC: these runs were not started with "
            "`ballast-guard`, and undeclared work is only lowered in priority, which frees no "
            "memory and stops no growth."
        )
    if name == "guarded":
        lines.append(
            "The runs wait for room. With the model, the virtual machine and Node resident the "
            "host stays at warning, so they start only after Ollama unloaded its idle model; "
            "with --model-stays they never start."
        )
    return "\n".join(lines)


def comparison(results: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
    """One row for each result: when something was done, and how it ended."""

    def moment(value: float | None) -> str:
        return "never" if value is None else f"{value:g} s"

    rows = []
    for result in results:
        decisions = result.get("decisions", [])
        finished = sum(run["outcome"] == "finished" for run in result["runs"])
        holding = next((each for each in decisions if each[1] in ("wait", "pause")), None)
        rows.append(
            {
                "setup": "main" if result["scenario"] == "baseline" else result["scenario"],
                "first_action": "none"
                if not decisions
                else f"{decisions[0][1]} at {moment(decisions[0][0])}",
                "first_hold": "none"
                if holding is None
                else f"{holding[1]} at {moment(holding[0])}",
                "critical": "not read"
                if result["scenario"] == "baseline"
                else moment(result["first_level_s"].get("critical")),
                "panic": moment(result["panic_at_s"]),
                "peak_compressor": f"{result['peak_compressor_percent']}%",
                "runs_finished": f"{finished}/{len(result['runs'])}",
            }
        )
    return rows


def table(results: Sequence[dict[str, Any]]) -> str:
    columns = (
        "setup",
        "first_action",
        "first_hold",
        "critical",
        "panic",
        "peak_compressor",
        "runs_finished",
    )
    return _table(comparison(results), columns)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--baseline", action="store_true", help="what main does without the guard")
    mode.add_argument("--scenario", choices=(*SCENARIOS, "all"))
    mode.add_argument("--table", action="store_true", help="before and after, side by side")
    parser.add_argument("--model-stays", action="store_true", help="the model is never unloaded")
    parser.add_argument("--timeline", type=Path, default=TIMELINE)
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    logging.getLogger("ballastd").addHandler(logging.NullHandler())
    timeline = load(args.timeline)
    if args.model_stays:
        timeline["model_unload_s"] = timeline["end_s"] + 1
    if args.table:
        results = [baseline(timeline)]
        results += [scenario(each, timeline, model_stays=args.model_stays) for each in SCENARIOS]
        rows = comparison(results)
        print(json.dumps(rows, indent=2) if args.json else table(results))
        return 0
    if args.baseline:
        results = [baseline(timeline)]
    else:
        names = SCENARIOS if args.scenario == "all" else (args.scenario,)
        results = [scenario(each, timeline, model_stays=args.model_stays) for each in names]
    if args.json:
        print(json.dumps(results[0] if len(results) == 1 else results, indent=2))
    else:
        print("\n\n".join(show(result) for result in results))
    return 0


if __name__ == "__main__":
    sys.exit(main())
