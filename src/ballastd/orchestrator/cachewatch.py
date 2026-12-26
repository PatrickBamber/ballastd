"""How much of its KV cache each vLLM profile really uses, over days. For advice only.

vLLM takes its whole cache at the start, so the measured memory says nothing about the need.
The highest fill that was read is kept in the store, for the launch configuration that the
server was started with: another one starts from nothing. Readings are samples: a short peak in
between is missed, so the advice leaves room and asks for a day of watching first.
"""

from __future__ import annotations

import logging
from collections.abc import Container
from dataclasses import dataclass
from typing import Final

from ballastd.errors import BallastError
from ballastd.metrics import VllmReading
from ballastd.store import StateStore
from ballastd.store.sqlite import CacheUse

__all__ = ["CacheWatch"]

log = logging.getLogger("ballastd.cachewatch")

_NS: Final = 1_000_000_000
_KEEP_EVERY_NS: Final = 300 * _NS


@dataclass(slots=True)
class _Watched:
    use: CacheUse
    read_at_ns: int
    kept_at_ns: int


class CacheWatch:
    def __init__(self, store: StateStore, *, longest_gap_s: float) -> None:
        self._store = store
        self._gap = round(longest_gap_s * _NS)
        self._watched: dict[str, _Watched] = {}
        self.block_bytes: dict[str, int | None] = {}
        """Of each running server, from its last reading."""

    def keep_only(self, workload_ids: Container[str]) -> None:
        for gone in [w for w in self._watched if w not in workload_ids]:
            del self._watched[gone]
            self.block_bytes.pop(gone, None)

    def note(self, workload_id: str, reading: object, now_ns: int, *, extra: bool = False) -> None:
        """One reading of a running server. A failure to keep it is never more than logged.

        ``extra``: one between the regular readings. It can raise the peak, but does not
        count as a busy reading, whose number says for how long the server was in use."""
        if not isinstance(reading, VllmReading) or reading.kv_cache is None:
            return
        self.block_bytes[workload_id] = reading.block_bytes
        size, one = reading.kv_cache_bytes, reading.conversation_bytes
        if size is None or one is None:
            return
        try:
            record = self._store.get_workload(workload_id)
            if record is None or record.launch is None:
                return
            found = CacheUse(
                spec_name=record.spec_name,
                launch=record.launch,
                reserved_bytes=size,
                conversation_bytes=one,
                peak_bytes=min(size, round(reading.kv_cache * size)),
                busy_readings=int(bool(reading.running) and not extra),
            )
            self._note(workload_id, found, now_ns)
        except BallastError as exc:
            log.warning("keeping the cache use of %s failed: %s", workload_id, exc)

    def _note(self, workload_id: str, found: CacheUse, now_ns: int) -> None:
        size = found.reserved_bytes
        kept = self._store.cache_use(found.spec_name, found.launch)
        if kept is not None and kept.reserved_bytes != size:
            kept = None
        watched = self._watched.get(workload_id)
        if watched is None or watched.use.reserved_bytes != size:
            start = kept or found.model_copy(update={"peak_bytes": 0, "busy_readings": 0})
            watched = _Watched(start, now_ns, now_ns)
        elapsed = now_ns - watched.read_at_ns
        peak_kept = -1 if kept is None else kept.peak_bytes
        use = found.model_copy(
            update={
                "peak_bytes": max(peak_kept, watched.use.peak_bytes, found.peak_bytes),
                "watched_ns": watched.use.watched_ns + (elapsed if elapsed <= self._gap else 0),
                "busy_readings": watched.use.busy_readings + found.busy_readings,
            }
        )
        kept_at = watched.kept_at_ns
        if use.peak_bytes > peak_kept or now_ns - kept_at >= _KEEP_EVERY_NS:
            self._store.keep_cache_use(use)
            kept_at = now_ns
        self._watched[workload_id] = _Watched(use, now_ns, kept_at)
