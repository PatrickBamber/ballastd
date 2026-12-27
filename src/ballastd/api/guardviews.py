"""Connects the two reads about the memory of this computer to the daemon.

``GET /host/live`` measures what this version can, and takes the rest from the newest records of
the recorder log; ``GET /flight-recorder`` reads that log as a whole. Neither writes anything.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from functools import partial
from pathlib import Path

from fastapi import FastAPI, Request

from ballastd import flightlog
from ballastd.api.flightrecorder import register_flight_recorder
from ballastd.api.hostlive import (
    MADE_UP,
    HostLiveMonitor,
    Recorded,
    host_source,
    register_host_live,
)
from ballastd.api.hostviews import CompressorFigures
from ballastd.config import DriverKind

__all__ = ["recorded_now", "register_guard_views"]


def recorded_now(state_dir: Path, boot: Callable[[], str | None]) -> Recorded | None:
    """The newest figures that only the recorder log of this boot knows."""
    raw = boot()
    if raw is None:
        return None
    sample, programs = flightlog.latest(
        state_dir / flightlog.LOG_DIRECTORY, flightlog.boot_hash(raw), guard=state_dir
    )
    compressor = None
    if sample is not None and (
        sample.compressor_bytes is not None or sample.compressor_segments_used is not None
    ):
        compressor = CompressorFigures(
            segments_used=sample.compressor_segments_used,
            segments_limit=sample.compressor_segments_limit,
            percent=flightlog.compressor_percent(sample),
            bytes=sample.compressor_bytes,
        )
    return Recorded(
        sample_at=None if sample is None else sample.at,
        compressor=compressor,
        swapfiles=None if sample is None else sample.swapfiles,
        programs_at=None if programs is None else programs.at,
        programs=None if programs is None else flightlog.program_views(programs.programs),
    )


def register_guard_views(
    app: FastAPI,
    *,
    driver: DriverKind,
    state_dir: Path,
    boot: Callable[[], str | None],
    reader: Callable[[Request], Awaitable[None]],
) -> None:
    """``boot`` gives the raw id of the current boot, or ``None`` before the daemon started.

    A daemon with a made-up host does not show the log that a real one left in ``state_dir``.
    """
    recorded = partial(recorded_now, state_dir, boot)
    source = host_source(driver)
    log_of = None if driver in MADE_UP else state_dir
    register_host_live(app, HostLiveMonitor(source, recorded), reader)
    register_flight_recorder(app, lambda: log_of, boot, reader)
