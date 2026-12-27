"""One benchmark at a time for the daemon, in a process of its own, and the results it keeps."""

from __future__ import annotations

import asyncio
import json
import subprocess
import tempfile
import threading
from collections.abc import Sequence
from contextlib import suppress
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

    def _start(self, temporary: str) -> subprocess.Popen[bytes]:
        with self._guard:
            if self._closed:
                raise BenchFailed("the daemon is shutting down")
            self._child = subprocess.Popen(  # noqa: S603
                self._command,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                env={**clean_environ(), **dict.fromkeys(("TMPDIR", "TEMP", "TMP"), temporary)},
                creationflags=no_window(),
            )
            return self._child

    def _run(self, job: bytes, timeout_s: float) -> BenchResult:
        if not self._busy.acquire(blocking=False):
            raise BenchRunning("a benchmark is running already")
        try:
            with tempfile.TemporaryDirectory(
                prefix="ballast-bench-", ignore_cleanup_errors=True
            ) as temporary:
                try:
                    child = self._start(temporary)
                except OSError as exc:
                    raise BenchFailed(f"it could not be started ({type(exc).__name__})") from exc
                with child:
                    output = _output(child, job, timeout_s)
            return _answer(output)
        finally:
            with self._guard:
                self._child = None
            self._busy.release()


def _output(child: subprocess.Popen[bytes], job: bytes, timeout_s: float) -> bytes:
    """Standard input stays open meanwhile: the worker ends when it closes, so also if this
    daemon is killed."""
    assert child.stdin is not None  # noqa: S101
    assert child.stdout is not None  # noqa: S101
    ran_out = threading.Event()

    def stop() -> None:
        ran_out.set()
        child.kill()

    late = threading.Timer(timeout_s, stop)
    late.daemon = True
    late.start()
    try:
        child.stdin.write(job + b"\n")
        child.stdin.flush()
        output = child.stdout.read()
    except OSError as exc:
        with suppress(OSError):
            child.stdin.close()
        raise BenchFailed(f"it ended at once ({type(exc).__name__})") from exc
    finally:
        late.cancel()
        child.kill()
    if ran_out.is_set():
        raise BenchFailed("it did not end in time")
    return output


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
