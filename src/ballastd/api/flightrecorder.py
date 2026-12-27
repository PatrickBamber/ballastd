"""``GET /flight-recorder``: what the recorder log says about the last runs. It only reads.

The answer holds no path, no text of an exception and no boot id.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any, Final, Literal

from fastapi import Depends, FastAPI, Request
from fastapi.responses import JSONResponse
from pydantic import ValidationError

from ballastd import flightlog
from ballastd.api.hostviews import (
    FlightEventView,
    FlightProgramsView,
    FlightRecorderQuery,
    FlightRecorderResponse,
    FlightRunView,
    FlightSampleView,
    RunEnd,
)

__all__ = ["register_flight_recorder"]

_Platform = Literal["linux", "darwin", "win32", "other"]
_PLATFORMS: Final[dict[str, _Platform]] = {"linux": "linux", "darwin": "darwin", "win32": "win32"}
_UNCLEAN: Final = frozenset({"computer", "daemon", "unknown"})
_Signature = tuple[tuple[str, int, int], ...]


class _UnknownRun(LookupError):
    pass


class _Recorder:
    """The parsed log, kept while names, sizes and times of its files stay the same."""

    def __init__(self) -> None:
        self.lock = asyncio.Lock()
        self._key: tuple[Path, _Signature] | None = None
        self._read: tuple[flightlog.LogRead, tuple[flightlog.Run, ...]] | None = None
        self._events: dict[tuple[int, RunEnd], list[flightlog.Event]] = {}

    def load(self, state_dir: Path | None) -> tuple[flightlog.LogRead, tuple[flightlog.Run, ...]]:
        if state_dir is None:
            return flightlog.LogRead((), 0, missing=True, failed=False), ()
        directory = state_dir / flightlog.LOG_DIRECTORY
        signature = flightlog.signature(directory, guard=state_dir)
        key = None if signature is None else (state_dir, signature)
        if self._read is not None and key is not None and key == self._key:
            return self._read
        self._events = {}
        read = flightlog.read_log(directory, guard=state_dir)
        parsed = read, flightlog.split_runs(read.records)
        self._key, self._read = (None, None) if read.failed else (key, parsed)
        return parsed

    def events(self, run: flightlog.Run, end: RunEnd) -> list[flightlog.Event]:
        """The events of a run of the last :meth:`load`, worked out once."""
        found = self._events.get((run.id, end))
        if found is None:
            found = self._events[run.id, end] = flightlog.run_events(run, end)
        return found


def _end(
    run: flightlog.Run,
    following: flightlog.Run | None,
    *,
    now: float,
    boot: str | None,
    whole: bool,
) -> RunEnd:
    """``whole``: every file could be read. Else a clean stop may be in one that could not."""
    end = flightlog.run_end(run, following, now=now, boot=boot)
    return end if whole or end not in {"computer", "daemon"} else "unknown"


def _error(
    status: int, code: str, message: str, details: list[dict[str, Any]] | None = None
) -> JSONResponse:
    body = {"error": {"code": code, "message": message, "details": details or []}}
    return JSONResponse(body, status_code=status)


def _invalid(details: list[dict[str, Any]]) -> JSONResponse:
    return _error(422, "validation_error", "request validation failed", details)


def _detail(name: str, message: str, kind: str) -> dict[str, Any]:
    return {"loc": ["query", name], "msg": message, "type": kind}


def _query(request: Request) -> FlightRecorderQuery | JSONResponse:
    pairs = request.query_params.multi_items()
    names = [name for name, _ in pairs]
    repeated = sorted({name for name in names if names.count(name) > 1})
    if repeated:
        return _invalid([_detail(name, "given more than once", "repeated") for name in repeated])
    try:
        query = FlightRecorderQuery.model_validate(dict(pairs))
    except ValidationError as exc:
        return _invalid(
            [
                _detail(".".join(map(str, e["loc"])), e["msg"], e["type"])
                for e in exc.errors(include_input=False, include_url=False)
            ]
        )
    if query.since is not None and query.until is not None and query.since > query.until:
        return _invalid([_detail("since", "since is later than until", "value_error")])
    return query


def _sample(sample: flightlog.Sample) -> FlightSampleView:
    return FlightSampleView(
        at=sample.at,
        memory_total_bytes=sample.mem_total_bytes,
        memory_available_bytes=sample.mem_available_bytes,
        compressor_percent=flightlog.compressor_percent(sample),
        compressor_bytes=sample.compressor_bytes,
        swap_total_bytes=sample.swap_total_bytes,
        swap_used_bytes=sample.swap_used_bytes,
        swapfiles=sample.swapfiles,
        swapout_bytes_per_s=sample.swapout_bytes_per_s,
        disk_free_bytes=sample.disk_free_bytes,
        disk_total_bytes=sample.disk_total_bytes,
        commit_limit_bytes=sample.commit_limit_bytes,
        commit_available_bytes=sample.commit_available_bytes,
        psi_some_avg10=sample.psi_some_avg10,
        psi_full_avg10=sample.psi_full_avg10,
        pressure=sample.pressure,
        refusing=sample.refusing,
    )


def _programs(moment: flightlog.Programs) -> FlightProgramsView:
    return FlightProgramsView(at=moment.at, programs=flightlog.program_views(moment.programs))


def _event(event: flightlog.Event) -> FlightEventView:
    return FlightEventView(
        at=event.at,
        code=event.code,
        title=event.title,
        tone=event.tone,
        decision=event.decision,
        reasons=event.reasons,
        figures=event.figures,
    )


def _summary(run: flightlog.Run, end: RunEnd, events: list[flightlog.Event]) -> FlightRunView:
    return FlightRunView(
        id=run.id,
        started_at=run.started_at,
        last_at=run.last_at,
        end=end,
        platform=_PLATFORMS.get(run.platform, "other"),
        samples=len(run.samples),
        alarms=sum(event.tone in ("critical", "warning") for event in events),
        worst=run.worst,
    )


def _answer(
    read: flightlog.LogRead,
    runs: tuple[flightlog.Run, ...],
    query: FlightRecorderQuery,
    events_of: Callable[[flightlog.Run, RunEnd], list[flightlog.Event]],
    *,
    now: float,
    boot: str | None,
) -> FlightRecorderResponse:
    if not runs:
        if query.run is not None and not read.failed:
            raise _UnknownRun
        return FlightRecorderResponse(
            state="failed" if read.failed else "empty",
            now=now,
            unreadable_lines=read.unreadable_lines,
        )
    following = [*runs[1:], None]
    ends = [
        _end(run, after, now=now, boot=boot, whole=not read.failed)
        for run, after in zip(runs, following, strict=True)
    ]
    events = [events_of(run, end) for run, end in zip(runs, ends, strict=True)]
    if query.run is None:
        unclean = [i for i, end in enumerate(ends) if end in _UNCLEAN]
        index = unclean[-1] if unclean else len(runs) - 1
    else:
        found = [i for i, run in enumerate(runs) if run.id == query.run]
        if not found:
            raise _UnknownRun
        index = found[0]
    run, after = runs[index], following[index]
    since = 0.0 if query.since is None else query.since
    until = float("inf") if query.until is None else query.until
    samples = [sample for sample in run.samples if since <= sample.at <= until]
    moments = [moment for moment in run.programs if since <= moment.at <= until]
    kept, dropped = flightlog.cap_events([e for e in events[index] if since <= e.at <= until])
    shown = flightlog.thin(samples, query.limit)
    return FlightRecorderResponse(
        state="ok",
        now=now,
        runs=tuple(
            _summary(*each) for each in reversed(list(zip(runs, ends, events, strict=True)))
        ),
        run=run.id,
        samples=tuple(map(_sample, shown)),
        programs=tuple(
            _programs(moments[i]) for i in flightlog.spread(len(moments), flightlog.MAX_MOMENTS)
        ),
        events=tuple(map(_event, kept)),
        thinned=len(shown) < len(samples),
        events_dropped=dropped,
        unreadable_lines=read.unreadable_lines,
        before_s=None if after is None else max(0.0, after.started_at - run.last_at),
    )


def register_flight_recorder(
    app: FastAPI,
    state_dir: Callable[[], Path | None],
    boot: Callable[[], str | None],
    reader: Callable[[Request], Awaitable[None]],
    *,
    clock: Callable[[], float] = time.time,
) -> None:
    """Add ``GET /flight-recorder``. ``boot`` gives the raw id of the current boot.

    ``state_dir`` gives ``None`` if there is no log to show, as the host is made up."""
    recorder = _Recorder()

    def build(
        where: Path | None, query: FlightRecorderQuery, current: str | None
    ) -> dict[str, Any]:
        read, runs = recorder.load(where)
        answer = _answer(read, runs, query, recorder.events, now=clock(), boot=current)
        return answer.model_dump(mode="json")

    @app.get("/flight-recorder", dependencies=[Depends(reader)])
    async def flight_recorder(request: Request) -> JSONResponse:
        query = _query(request)
        if isinstance(query, JSONResponse):
            return query
        raw = boot()
        current = None if raw is None else flightlog.boot_hash(raw)
        try:
            async with recorder.lock:
                body = await asyncio.to_thread(build, state_dir(), query, current)
        except _UnknownRun:
            return _error(404, "unknown_run", "no such run in the log")
        return JSONResponse(body)
