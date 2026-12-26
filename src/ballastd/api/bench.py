"""One benchmark at a time for the daemon, in a process of its own, and the results it keeps."""

from __future__ import annotations

import asyncio
import json
import subprocess
import threading
from collections.abc import Sequence
from dataclasses import dataclass

from pydantic import ValidationError

from ballastd.advancedsettings import AdvancedSettings
from ballastd.bench import GRACE_S
from ballastd.bench.private import clean_environ, module_command, no_window
from ballastd.bench.result import (
    BenchResult,
    Machine,
    latest_run,
    load_run,
    machine_class,
    output_folder,
)
from ballastd.errors import BenchFailed, BenchOutputRefused, BenchRunning
from ballastd.topology import Topology

__all__ = ["Benchmarks", "KeptResult", "kept_result"]


@dataclass(frozen=True, slots=True)
class KeptResult:
    result: BenchResult
    here: Machine


def kept_result(settings: AdvancedSettings, run_id: str | None) -> KeptResult:
    folder = output_folder(settings.bench_output_dir)
    result = latest_run(folder) if run_id is None else load_run(folder, run_id)
    return KeptResult(result, machine_class())


class Benchmarks:
    def __init__(self, command: Sequence[str] | None = None) -> None:
        self._command = tuple(command or module_command("ballastd.bench.worker"))
        self._busy = threading.Lock()
        self._guard = threading.Lock()
        self._child: subprocess.Popen[bytes] | None = None
        self._closed = False

    async def run(self, settings: AdvancedSettings, topology: Topology) -> BenchResult:
        job = json.dumps(
            {
                "settings": settings.model_dump(mode="json"),
                "topology": topology.model_dump(mode="json"),
            }
        ).encode()
        return await asyncio.to_thread(self._run, job, settings.bench_time_limit_s + GRACE_S)

    def close(self) -> None:
        """End a benchmark under way, and refuse new ones: a stop of the daemon does not wait."""
        with self._guard:
            self._closed = True
            if self._child is not None:
                self._child.kill()

    def _start(self) -> subprocess.Popen[bytes]:
        with self._guard:
            if self._closed:
                raise BenchFailed("the daemon is shutting down")
            self._child = subprocess.Popen(  # noqa: S603
                self._command,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                env=clean_environ(),
                creationflags=no_window(),
            )
            return self._child

    def _run(self, job: bytes, timeout_s: float) -> BenchResult:
        if not self._busy.acquire(blocking=False):
            raise BenchRunning("a benchmark is running already")
        try:
            try:
                child = self._start()
            except OSError as exc:
                raise BenchFailed(f"it could not be started ({type(exc).__name__})") from exc
            with child:
                try:
                    output, _ = child.communicate(job, timeout_s)
                except subprocess.TimeoutExpired as exc:
                    raise BenchFailed("it did not end in time") from exc
                finally:
                    if child.poll() is None:
                        child.kill()
            return _answer(output)
        finally:
            with self._guard:
                self._child = None
            self._busy.release()


def _answer(output: bytes) -> BenchResult:
    try:
        return BenchResult.model_validate_json(output)
    except ValidationError:
        pass
    try:
        error = json.loads(output)["error"]
        code, message = str(error["code"]), str(error["message"])
    except (ValueError, KeyError, TypeError) as exc:
        raise BenchFailed("it ended without a result") from exc
    raise (BenchOutputRefused if code == BenchOutputRefused.code else BenchFailed)(message)
