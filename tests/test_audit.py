"""Structured decision audit log (``ballastd.audit``): one INFO record per decision.

Each record carries ``record.audit`` (the structured fields) and renders as a
single ``event=... key=value`` line. These tests drive the real orchestrator
(simulated host) and the reaper, and check the fields each decision logs.
"""

from __future__ import annotations

import io
import logging
import re
from collections.abc import Iterator, Mapping
from pathlib import Path
from typing import Any

import pytest

from ballastd.audit import AUDIT_LOGGER, AuditEvent, AuditValue, audit, format_fields, listen
from ballastd.cli import configure_daemon_logging
from ballastd.errors import ProbeError, StateStoreUnavailable
from ballastd.lifecycle import WorkloadState
from ballastd.orchestrator import (
    InsufficientMemory,
    Orchestrator,
    Reaper,
    RecoveryBlocked,
    StartFailed,
    SweepReading,
    WorkloadPolicy,
    recover,
)
from ballastd.reservation import Reservation
from ballastd.store import DB_FILENAME, StateStore
from tests.test_orchestrator import run
from tests.test_orchestrator_harness import (
    BOOT,
    GIB,
    OTHER_BOOT,
    SPLIT,
    UMA,
    ManualClock,
    SimHost,
    make_orchestrator,
    spec,
)


class FailingSweeper:
    def read(self, targets: object, holds: object = None) -> SweepReading:
        raise ProbeError("no probes")


S = WorkloadState
TELEMETRY = (
    "observed_available",
    "debt",
    "reserved",
    "reservation_debt",
    "observed_headroom",
    "headroom",
    "floor",
)


@pytest.fixture
def store(tmp_path: Path) -> Iterator[StateStore]:
    s = StateStore.create(tmp_path / DB_FILENAME)
    yield s
    s.close()


@pytest.fixture
def audit_log(caplog: pytest.LogCaptureFixture) -> pytest.LogCaptureFixture:
    caplog.set_level(logging.INFO, logger=AUDIT_LOGGER)
    return caplog


def events(caplog: pytest.LogCaptureFixture, name: str | None = None) -> list[dict[str, Any]]:
    out = [r.audit for r in caplog.records if r.name == AUDIT_LOGGER]  # type: ignore[attr-defined]
    return [e for e in out if name is None or e["event"] == name]


def only(caplog: pytest.LogCaptureFixture, name: str, **match: object) -> dict[str, Any]:
    found = [e for e in events(caplog, name) if all(e.get(k) == v for k, v in match.items())]
    assert len(found) == 1, (name, match, events(caplog))
    return found[0]


def _orchestrator(store: StateStore, clock: ManualClock | None = None) -> Orchestrator:
    host = SimHost(UMA)
    for wid in ("low", "high", "big"):
        host.usage[wid] = {"host": (30 if wid == "big" else 20) * GIB}
    specs = [
        spec("low", {"host": 20 * GIB}, idle_ttl_s=5.0),
        spec("high", {"host": 20 * GIB}),
        spec("big", {"host": 30 * GIB}),
    ]
    policies = {"low": WorkloadPolicy(priority=0), "high": WorkloadPolicy(priority=10)}
    return make_orchestrator(host, store, specs, policies=policies, clock=clock or ManualClock())


# -- format -------------------------------------------------------------------------------


def test_format_is_single_line_and_unambiguous() -> None:
    line = format_fields(
        "workload.start_failed",
        {
            "workload_id": "vllm-1",
            "reason": 'not ready within 600s (readiness probe http://x: HTTP 503)\nnext="line"',
            "elapsed_s": 174.8,
            "whole": 10.0,
            "ok": True,
            "label": None,
            "empty": "",
        },
    )
    assert "\n" not in line
    assert line.startswith('event=workload.start_failed workload_id=vllm-1 reason="not ready')
    assert '\\nnext=\\"line\\""' in line
    assert 'elapsed_s=174.8 whole=10 ok=true label=- empty=""' in line


def test_audit_record_carries_structured_fields(audit_log: pytest.LogCaptureFixture) -> None:
    audit("drain.begin", close=True)
    (record,) = [r for r in audit_log.records if r.name == AUDIT_LOGGER]
    assert record.levelno == logging.INFO
    assert record.getMessage() == "event=drain.begin close=true"
    assert record.audit == {"event": "drain.begin", "close": True}  # type: ignore[attr-defined]


def test_serve_logging_lets_audit_through_at_warning_level() -> None:
    """``ballast serve --log-level warning`` (the default) still writes audit lines."""
    root = logging.getLogger()
    saved = (root.handlers[:], root.level, logging.getLogger(AUDIT_LOGGER).level)
    stream = io.StringIO()
    try:
        root.handlers = []
        configure_daemon_logging("warning")
        root.handlers[0].setStream(stream)  # type: ignore[attr-defined]
        logging.getLogger("ballastd").info("diagnostic noise")
        logging.getLogger("uvicorn.error").info("uvicorn noise")
        audit("lease.renew", lease_id="lease-1", owner="cli-me", expires_in_s=None)
        out = stream.getvalue()
        assert "noise" not in out
        assert re.search(
            r"INFO ballastd\.audit event=lease\.renew lease_id=lease-1 owner=cli-me "
            r"expires_in_s=-\n$",
            out,
        )
        configure_daemon_logging("warning", audit=False)
        audit("drain.begin", close=False)
        assert "drain.begin" not in stream.getvalue()
    finally:
        root.handlers, root.level = saved[0], saved[1]
        logging.getLogger(AUDIT_LOGGER).setLevel(saved[2])


# -- lease + workload lifecycle ---------------------------------------------------------


def test_lease_and_workload_lifecycle_events(
    store: StateStore, audit_log: pytest.LogCaptureFixture
) -> None:
    orch = _orchestrator(store)

    async def scenario() -> None:
        result = await orch.acquire("high", "agent", workload_id="high", ttl_s="never")
        lease_id = result.lease.lease_id
        acquired = only(audit_log, "lease.acquire", workload_id="high")
        assert acquired == {
            "event": "lease.acquire",
            "lease_id": lease_id,
            "workload_id": "high",
            "spec": "high",
            "owner": "agent",
            "mode": "new",
            "ttl_s": None,
            "idle_ttl_s": None,
        }
        reserved = only(audit_log, "workload.reserved", workload_id="high")
        assert reserved["charge"] == f"unified:{20 * GIB}"
        assert reserved["owner"] == "agent"
        assert reserved["headroom"].startswith("unified:")
        starting = only(audit_log, "workload.starting", workload_id="high")
        assert starting["readiness"] is None
        ready = only(audit_log, "workload.ready", workload_id="high")
        assert ready["lease_id"] == lease_id
        assert isinstance(ready["elapsed_s"], float)
        assert ready["elapsed_s"] >= 0
        assert ready["readiness"] == "alive"
        assert isinstance(ready["pid"], int)
        order = [e["event"] for e in events(audit_log) if e.get("workload_id") == "high"]
        assert order == [
            "lease.acquire",
            "workload.reserved",
            "workload.starting",
            "workload.ready",
        ]

        orch.renew(lease_id, "agent")
        renewed = only(audit_log, "lease.renew", lease_id=lease_id)
        assert renewed["expires_in_s"] is None  # standing lease

        await orch.release(lease_id, "agent")
        released = only(audit_log, "lease.release", lease_id=lease_id)
        assert released["owner"] == "agent"
        assert released["state"] == "running"
        stopping = only(audit_log, "workload.stopping", workload_id="high")
        assert stopping["previous"] == "running"
        assert stopping["reason"] == "lease_released"
        stopped = only(audit_log, "workload.stopped", workload_id="high")
        assert stopped["release"] == "verified"
        assert stopped["launched"] is True
        assert stopped["previous"] == "stopping"

    run(scenario())


def test_eviction_events_name_victim_charge_and_pool_context(
    store: StateStore, audit_log: pytest.LogCaptureFixture
) -> None:
    orch = _orchestrator(store)

    async def scenario() -> None:
        await orch.acquire("high", "a", workload_id="high")
        await orch.acquire("low", "a", workload_id="low")
        result = await orch.acquire("big", "b", workload_id="big")
        assert result.evicted == ("low",)
        eviction = only(audit_log, "eviction", victim="low")
        assert eviction["requester"] == "big"
        assert eviction["reason"] == "admission"
        assert eviction["victim_spec"] == "low"
        assert eviction["victim_owner"] == "a"
        assert eviction["charge"] == f"unified:{20 * GIB}"
        assert eviction["required"] == f"unified:{34 * GIB}"  # floor 4 + charge 30
        assert eviction["headroom"].startswith("unified:")
        assert eviction["recovered"] == f"unified:{20 * GIB}"
        assert only(audit_log, "workload.stopping", workload_id="low")["reason"] == "evicted"
        assert only(audit_log, "workload.stopped", workload_id="low")["release"] == "verified"
        assert not events(audit_log, "workload.stopped") or all(
            e["workload_id"] != "high" for e in events(audit_log, "workload.stopped")
        )

    run(scenario())


def test_failures_are_audited(store: StateStore, audit_log: pytest.LogCaptureFixture) -> None:
    host = SimHost(UMA)
    specs = [spec("huge", {"host": 59 * GIB}), spec("flaky", {"host": GIB})]
    orch = make_orchestrator(host, store, specs, readiness=lambda wid, _: False)
    host.external["unified"] = 10 * GIB  # unmanaged memory: 59 GiB can no longer fit
    host.refresh()

    async def scenario() -> None:
        with pytest.raises(InsufficientMemory):
            await orch.acquire("huge", "a", workload_id="huge")
        refused = only(audit_log, "workload.failed", workload_id="huge")
        assert refused["launched"] is False
        assert refused["previous"] == "pending"
        assert "InsufficientMemory" in refused["reason"]

        with pytest.raises(StartFailed):
            await orch.acquire("flaky", "a", workload_id="flaky")
        failed_start = only(audit_log, "workload.start_failed", workload_id="flaky")
        assert "not ready within" in failed_start["reason"]
        stopping = only(audit_log, "workload.stopping", workload_id="flaky")
        assert stopping["reason"] == "start_failed"
        failed = only(audit_log, "workload.failed", workload_id="flaky")
        assert failed["launched"] is True
        assert failed["release"] == "verified"

    run(scenario())


def test_reaper_lease_expiry_is_audited(
    store: StateStore, audit_log: pytest.LogCaptureFixture
) -> None:
    clock = ManualClock()
    orch = _orchestrator(store, clock)

    async def scenario() -> None:
        result = await orch.acquire("low", "agent", workload_id="low")
        clock.advance(6)  # idle_ttl_s = 5
        (reaped,) = await Reaper(orch).reap_once()
        assert reaped.released
        expired = only(audit_log, "lease.expire", lease_id=result.lease.lease_id)
        assert expired == {
            "event": "lease.expire",
            "lease_id": result.lease.lease_id,
            "workload_id": "low",
            "owner": "agent",
            "reason": "idle_expired",
        }
        stopping = only(audit_log, "workload.stopping", workload_id="low")
        assert stopping["reason"] == "idle_expired"
        assert only(audit_log, "workload.stopped", workload_id="low")["release"] == "verified"

    run(scenario())


# -- reservations + drain ----------------------------------------------------------------


def test_reservation_lifecycle_and_drain_events(
    store: StateStore, audit_log: pytest.LogCaptureFixture
) -> None:
    clock = ManualClock()
    orch = _orchestrator(store, clock)

    async def scenario() -> None:
        made = await orch.reserve(GIB, "render", ttl_s=60, label="blender job")
        rid = made.reservation.reservation_id
        created = only(audit_log, "reservation.create", reservation_id=rid)
        assert created["owner"] == "render"
        assert created["pool"] == "unified"
        assert created["bytes"] == GIB
        assert created["ttl_s"] == 60
        assert created["label"] == "blender job"
        orch.renew_reservation(rid, "render", ttl_s=120)
        assert only(audit_log, "reservation.renew", reservation_id=rid)["ttl_s"] == 120
        orch.release_reservation(rid, "render")
        assert only(audit_log, "reservation.release", reservation_id=rid)["reason"] == "owner"

        short = await orch.reserve(GIB, "bench", ttl_s=1)
        clock.advance(2)
        orch.expire_reservations()
        expired = only(
            audit_log, "reservation.expire", reservation_id=short.reservation.reservation_id
        )
        assert expired["reason"] == "expired"
        assert expired["owner"] == "bench"

        await orch.acquire("high", "agent", workload_id="high")
        kept = await orch.reserve(GIB, "render", ttl_s=60)
        report = await orch.drain_all()
        assert report.ok
        assert only(audit_log, "drain.begin") == {"event": "drain.begin", "close": False}
        end = only(audit_log, "drain.end")
        assert end["ok"] is True
        assert end["released_leases"] == 1
        assert end["released_reservations"] == 1
        assert end["stopped"] == "high"
        assert end["errors"] == 0
        kept_id = kept.reservation.reservation_id
        assert only(audit_log, "reservation.release", reservation_id=kept_id)["reason"] == "drain"
        assert only(audit_log, "workload.stopping", workload_id="high")["reason"] == "drain"

    run(scenario())


def test_reservation_events_carry_pool_telemetry(
    store: StateStore, audit_log: pytest.LogCaptureFixture
) -> None:
    """Every reservation event logs observed and conservative headroom of its own pool only."""
    clock = ManualClock()
    host = SimHost(SPLIT)
    host.usage["w"] = {"host": 5 * GIB}
    orch = make_orchestrator(host, store, [spec("w", {"host": 8 * GIB})], clock=clock)

    def telemetry(event: str, rid: str) -> dict[str, int]:
        fields = only(audit_log, event, reservation_id=rid)
        assert (fields["pool"], fields["bytes"]) == ("ram", 12 * GIB)
        (line,) = [
            r.getMessage()
            for r in audit_log.records
            if r.name == AUDIT_LOGGER and f"event={event} reservation_id={rid} " in r.getMessage()
        ]
        assert "\n" not in line
        parsed = dict(token.split("=", 1) for token in line.split(" "))
        out: dict[str, int] = {}
        for key in TELEMETRY:
            assert parsed[key] == fields[key]
            pool, amount = parsed[key].split(":")
            assert pool == "ram"
            out[key] = int(amount) // GIB
        assert out["observed_headroom"] - out["headroom"] == out["reserved"]
        return out

    async def scenario() -> None:  # nothing attributes them: owed in full throughout
        await orch.acquire("w", "agent", workload_id="w")  # uses 5 of its 8 GiB: debt 3
        made = await orch.reserve(12 * GIB, "render", pool_id="ram", ttl_s=60)
        rid = made.reservation.reservation_id
        assert telemetry("reservation.create", rid) == {
            "observed_available": 59,
            "debt": 3,
            "reserved": 12,
            "reservation_debt": 12,
            "observed_headroom": 56,
            "headroom": 44,
            "floor": 4,
        }
        host.external["ram"] = 10 * GIB  # the external job allocates
        host.refresh()
        await orch.sweep()
        orch.renew_reservation(rid, "render")
        in_use = {
            "observed_available": 49,
            "debt": 3,
            "reserved": 12,
            "reservation_debt": 12,
            "observed_headroom": 46,
            "headroom": 34,
            "floor": 4,
        }
        assert telemetry("reservation.renew", rid) == in_use
        orch.release_reservation(rid, "render")
        assert telemetry("reservation.release", rid) == {
            **in_use,
            "reserved": 0,
            "reservation_debt": 0,
            "headroom": 46,
        }

        short = (await orch.reserve(12 * GIB, "bench", pool_id="ram", ttl_s=1)).reservation
        clock.advance(2)
        await Reaper(orch).reap_once()
        assert telemetry("reservation.expire", short.reservation_id) == {
            **in_use,
            "reserved": 0,
            "reservation_debt": 0,
            "headroom": 46,
        }

    run(scenario())


def test_reservations_dropped_by_recovery_are_audited(
    tmp_path: Path, audit_log: pytest.LogCaptureFixture
) -> None:
    clock = ManualClock()
    now = clock()

    def make(rid: str, **changes: Any) -> Reservation:
        base: dict[str, Any] = {
            "reservation_id": rid,
            "pool_id": "unified",
            "bytes_": GIB,
            "owner": "render",
            "boot_id": BOOT,
            "ttl_s": 600.0,
            "now_ns": now,
        }
        return Reservation.create(**{**base, **changes})

    host = SimHost(UMA)
    with StateStore.create(tmp_path / "recovery.db") as db:
        for reservation in (
            make("rsv-live"),
            make("rsv-expired", ttl_s=1.0),
            make("rsv-boot", boot_id=OTHER_BOOT),
            make("rsv-clock", now_ns=now + 10**15),
            make("rsv-pool", pool_id="gone"),
            make("rsv-size", bytes_=1000 * GIB),
        ):
            db.insert_reservation(reservation)
        clock.advance(2)

        def recovering(sweeper: Any) -> Any:
            return recover(
                store=db,
                topology=UMA,
                driver=host,
                sweeper=sweeper,
                cgroups=host.probe,
                specs=[],
                boot_id=BOOT,
                clock=clock,
            )

        # Drops are durable even if recovery is blocked, so they are audited even then.
        with pytest.raises(RecoveryBlocked):
            run(recovering(FailingSweeper()))
        run(recovering(make_orchestrator(host, db, [])._sweeper))  # nothing is logged twice

    logged = {e["reservation_id"]: (e["event"], e["reason"], e["pool"]) for e in events(audit_log)}
    assert len(events(audit_log)) == len(logged)
    assert logged == {
        "rsv-expired": ("reservation.expire", "expired", "unified"),
        "rsv-boot": ("reservation.release", "previous_boot", "unified"),
        "rsv-clock": ("reservation.release", "clock_reset", "unified"),
        "rsv-pool": ("reservation.release", "unknown_pool", "gone"),
        "rsv-size": ("reservation.release", "exceeds_pool", "unified"),
    }
    for event in events(audit_log):
        assert (event["owner"], event["bytes"]) == (
            "render",
            (1000 if event["reason"] == "exceeds_pool" else 1) * GIB,
        )
        assert {event[key] for key in TELEMETRY} == {f"{event['pool']}:-"}


def test_audit_lines_never_contain_secrets(
    store: StateStore, audit_log: pytest.LogCaptureFixture
) -> None:
    """Workload env (where secrets live) and argv never reach the audit log."""
    secret = "hf_" + "s" * 32
    host = SimHost(UMA)
    workload = spec(
        "vllm",
        {"host": GIB},
        launch={"argv": ["/usr/bin/vllm", f"--api-key={secret}"], "env": {"HF_TOKEN": secret}},
    )
    orch = make_orchestrator(host, store, [workload])

    async def scenario() -> None:
        result = await orch.acquire("vllm", "agent")
        await orch.release(result.lease.lease_id, "agent")

    run(scenario())
    text = "\n".join(r.getMessage() for r in audit_log.records)
    assert events(audit_log)
    assert secret not in text


# -- review regressions: audit only what was committed -------------------------------------


def test_c1_controls_are_quoted() -> None:
    line = format_fields("reservation.create", {"label": "job\x9b31mFAKE", "x": "a\u2028b"})
    assert "\x9b" not in line
    assert "\u2028" not in line
    assert 'label="job\\u009b31mFAKE"' in line


def test_no_phantom_lease_expire_when_released_after_the_scan(
    store: StateStore, audit_log: pytest.LogCaptureFixture
) -> None:
    clock = ManualClock()
    orch = _orchestrator(store, clock)

    async def scenario() -> None:
        result = await orch.acquire("low", "agent", workload_id="low")
        clock.advance(6)  # idle_ttl_s = 5: due for reaping
        reaper = Reaper(orch)
        scan = reaper.scan

        async def racing_scan() -> Any:
            decisions = await scan()
            assert [d.workload_id for d in decisions] == ["low"]
            # The owner releases while the reaper is between its scan and acting.
            await orch.release(result.lease.lease_id, "agent", wait=False)
            return decisions

        reaper.scan = racing_scan  # type: ignore[method-assign]
        await reaper.reap_once()
        await orch.drain()
        assert events(audit_log, "lease.expire") == []  # was: a phantom lease.expire
        assert len(events(audit_log, "lease.release")) == 1
        assert only(audit_log, "workload.stopped", workload_id="low")["release"] == "verified"

    run(scenario())


def test_lease_release_is_audited_only_after_its_commit(
    store: StateStore, audit_log: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    orch = _orchestrator(store)

    async def scenario() -> None:
        result = await orch.acquire("high", "agent", workload_id="high")
        lid = result.lease.lease_id

        def refuse(*_: object, **__: object) -> None:
            raise StateStoreUnavailable("disk full")

        with monkeypatch.context() as patch:
            patch.setattr(store, "request_release", refuse)
            with pytest.raises(StateStoreUnavailable):
                await orch.release(lid, "agent")
        assert events(audit_log, "lease.release") == []  # was audited despite the failure
        assert orch.ledger.entry("high").state is S.RUNNING
        await orch.release(lid, "agent", wait=False)
        await orch.release(lid, "agent")  # already STOPPING: nothing new committed
        assert len(events(audit_log, "lease.release")) == 1

    run(scenario())


def test_listeners_hear_decisions_until_they_unsubscribe() -> None:
    heard: list[tuple[AuditEvent, dict[str, AuditValue]]] = []

    def hear(event: AuditEvent, fields: Mapping[str, AuditValue]) -> None:
        heard.append((event, dict(fields)))

    first, second = listen(hear), listen(hear)
    try:
        audit("guard.refuse", errors=1)
        assert heard == [("guard.refuse", {"errors": 1})] * 2
        first()
        first()
        audit("guard.clear")
        assert heard[2:] == [("guard.clear", {})]
    finally:
        first()
        second()
    audit("guard.clear")
    assert len(heard) == 3


def test_listeners_hear_decisions_while_the_audit_log_is_off(
    caplog: pytest.LogCaptureFixture,
) -> None:
    heard: list[AuditEvent] = []
    logger = logging.getLogger(AUDIT_LOGGER)
    level = logger.level
    logger.setLevel(logging.CRITICAL + 1)
    stop = listen(lambda event, _: heard.append(event))
    try:
        audit("drain.begin", close=True)
    finally:
        stop()
        logger.setLevel(level)
    assert heard == ["drain.begin"]
    assert not [r for r in caplog.records if r.name == AUDIT_LOGGER]


def test_a_failing_listener_breaks_nothing_and_is_reported_once_without_the_fields(
    audit_log: pytest.LogCaptureFixture,
) -> None:
    def fail(_: AuditEvent, fields: Mapping[str, AuditValue]) -> None:
        raise RuntimeError(str(dict(fields)))

    heard: list[AuditEvent] = []
    stops = [listen(fail), listen(lambda event, _: heard.append(event))]
    try:
        audit("lease.renew", owner="cli-someone")
        audit("lease.renew", owner="cli-someone")
    finally:
        for stop in stops:
            stop()
    assert heard == ["lease.renew", "lease.renew"]
    (warning,) = [r for r in audit_log.records if r.levelno == logging.WARNING]
    assert warning.name == "ballastd"
    assert warning.getMessage() == "an audit listener failed (RuntimeError)"
    assert warning.exc_info is None
    assert len(events(audit_log)) == 2


def test_a_listener_cannot_change_the_logged_fields(
    audit_log: pytest.LogCaptureFixture,
) -> None:
    def spoil(_: AuditEvent, fields: Mapping[str, AuditValue]) -> None:
        assert isinstance(fields, dict)
        fields["close"] = False

    stop = listen(spoil)
    try:
        audit("drain.begin", close=True)
    finally:
        stop()
    assert only(audit_log, "drain.begin")["close"] is True
