"""What ballastd knows of vLLM: its demand at the start, and a KV cache that is too big."""

from __future__ import annotations

import asyncio
import contextlib
import os
import sqlite3
from functools import partial
from pathlib import Path
from typing import Any

import pytest

from ballastd.api.schemas import PlanResponse
from ballastd.errors import StateStoreCorrupt
from ballastd.failedoutput import keep
from ballastd.launchfingerprint import LaunchFingerprint
from ballastd.lease import ProcessIdentity
from ballastd.metrics import (
    VllmReading,
    _vllm,
    is_vllm_command,
    vllm_max_requests,
    vllm_memory_share,
)
from ballastd.orchestrator import StartFailed
from ballastd.orchestrator.advice import AdvisedWorkload, SeenCache, advise
from ballastd.orchestrator.cachewatch import CacheWatch
from ballastd.store import DB_FILENAME, StateStore
from ballastd.store.sqlite import LAUNCHES_KEPT, CacheUse
from ballastd.workload import WorkloadSpec
from tests.helpers import UMA
from tests.test_orchestrator_harness import GIB, SimHost, make_orchestrator, spec
from tests.test_orchestrator_recovery import _recover
from tests.test_webui import NODE
from tests.test_webui_dashboard import profile, show

NS = 1_000_000_000
INFO = (
    'vllm:cache_config_info{engine="0",kv_cache_max_concurrency="4.0",'
    'kv_cache_memory_bytes="8589934592",num_gpu_blocks="256"} 1.0\n'
)


@pytest.mark.parametrize(
    ("argv", "share"),
    [
        (["vllm", "serve", "m", "--gpu-memory-utilization", "0.8"], 0.8),
        (["--gpu_memory_utilization=0.8", "--gpu-memory-utilization=0.5"], 0.5),
        (["--gpu-memory-utilization"], None),
        (["--gpu-memory-utilization", "80"], None),
        (["--gpu-memory-utilization", "nan"], None),
        (["vllm", "serve", "m"], None),
    ],
)
def test_the_share_a_command_asks_for(argv: list[str], share: float | None) -> None:
    assert vllm_memory_share(argv) == share


@pytest.mark.parametrize(
    ("argv", "vllm"),
    [
        (["vllm", "serve", "m"], True),
        (["/opt/venv/bin/vllm", "serve", "m"], True),
        (["python3", "-m", "vllm.entrypoints.openai.api_server"], True),
        (["--ipc=host", "vllm/vllm-openai:nightly", "--model", "m"], True),
        (["nvcr.io/nvidia/vllm:25.11-py3", "m"], True),
        (["llama-server", "-m", "/models/vllm-test/m.gguf"], False),
        (["python3", "vllm_client.py"], False),
        (["llama-server", "--model-dir", "/models/vllm"], False),
        (["--init", "vllm/vllm-openai", "--model", "m"], True),
    ],
)
def test_which_commands_run_vllm(argv: list[str], *, vllm: bool) -> None:
    assert is_vllm_command(argv) is vllm


def test_the_size_of_the_cache_and_of_one_conversation() -> None:
    found = _vllm(INFO)
    assert (found.kv_cache_bytes, found.conversation_bytes) == (8 * GIB, 2 * GIB)
    assert found.block_bytes == 8 * GIB // 256
    assert vllm_max_requests(["--max-num-seqs", "32"]) == 32
    assert vllm_max_requests(["--max-num-seqs", "x"]) == 256


@pytest.mark.parametrize(
    "text",
    ["", INFO * 2, INFO.replace("8589934592", "None"), INFO.replace("4.0", "0.0"), INFO[:60]],
)
def test_a_cache_that_is_not_certain_is_unknown(text: str) -> None:
    found = _vllm(text)
    assert (found.kv_cache_bytes, found.conversation_bytes) == (None, None)


def reading(fill: float, running: float = 1, size: int = 8 * GIB) -> VllmReading:
    return VllmReading(
        kv_cache=fill, running=running, kv_cache_bytes=size, conversation_bytes=2 * GIB
    )


@pytest.fixture
def store(tmp_path: Path) -> Any:
    with StateStore.create(tmp_path / DB_FILENAME) as made:
        yield made


def served(length: int) -> WorkloadSpec:
    argv = ["vllm", "serve", "m", "--kv-cache-memory-bytes", "8G", "--max-model-len", str(length)]
    return spec("llm", {"host": 8 * GIB}, launch={"argv": argv})


A, B = served(4096), served(8192)
LAUNCH_A = LaunchFingerprint.of(spec("llm", {"host": 8 * GIB}).launch)


def running(store: StateStore, profile_: WorkloadSpec | None = None) -> None:
    host = SimHost(UMA)
    orch = make_orchestrator(host, store, [profile_ or spec("llm", {"host": 8 * GIB})])
    asyncio.run(orch.acquire("llm", "agent", workload_id="llm-1"))


def test_the_peak_and_the_time_survive_a_restart(store: StateStore) -> None:
    running(store)
    watch = CacheWatch(store, longest_gap_s=60)
    for second, fill in ((0, 0.1), (30, 0.25), (330, 0.0), (360, 0.0)):
        watch.note("llm-1", reading(fill, running=bool(fill)), second * NS)
    kept = store.cache_use("llm", LAUNCH_A)
    assert kept is not None
    assert (kept.peak_bytes, kept.busy_readings) == (2 * GIB, 2)
    assert kept.watched_ns == 30 * NS
    again = CacheWatch(store, longest_gap_s=60)
    for second in range(400, 740, 30):
        again.note("llm-1", reading(0.0, running=0), second * NS)
    after = store.cache_use("llm", LAUNCH_A)
    assert after is not None
    assert after.peak_bytes == 2 * GIB
    assert after.watched_ns == kept.watched_ns + 300 * NS


def test_an_extra_reading_only_raises_the_peak(store: StateStore) -> None:
    running(store)
    watch = CacheWatch(store, longest_gap_s=60)
    watch.note("llm-1", reading(0.1), 0)
    for step in range(1, 9):
        watch.note("llm-1", reading(0.5), step * NS // 4, extra=True)
    kept = store.cache_use("llm", LAUNCH_A)
    assert kept is not None
    assert (kept.peak_bytes, kept.busy_readings) == (4 * GIB, 1)


def test_another_size_starts_from_nothing(store: StateStore) -> None:
    running(store)
    watch = CacheWatch(store, longest_gap_s=60)
    watch.note("llm-1", reading(0.5), 0)
    watch.note("llm-1", reading(0.0, size=4 * GIB), 10 * NS)
    kept = store.cache_use("llm", LAUNCH_A)
    assert kept is not None
    assert (kept.reserved_bytes, kept.peak_bytes, kept.watched_ns) == (4 * GIB, 0, 0)


def test_what_was_not_read_is_not_kept(store: StateStore) -> None:
    running(store)
    watch = CacheWatch(store, longest_gap_s=60)
    watch.note("llm-1", None, 0)
    watch.note("llm-1", VllmReading(kv_cache=0.5), 0)
    watch.note("gone", reading(0.5), 0)
    assert store.cache_use("llm", LAUNCH_A) is None


def used(launch: LaunchFingerprint, name: str = "llm", **figures: int) -> CacheUse:
    values = {"reserved_bytes": GIB, "conversation_bytes": GIB, "peak_bytes": 1, **figures}
    return CacheUse(
        spec_name=name,
        launch=launch,
        watched_ns=values.pop("watched_ns", 0),
        busy_readings=values.pop("busy_readings", 0),
        **values,
    )


def numbered(number: int) -> LaunchFingerprint:
    return LaunchFingerprint(digest=f"{number:064x}")


def start(orch: Any, workload_id: str) -> None:
    asyncio.run(orch.acquire("llm", "agent", workload_id=workload_id))


def test_a_peak_belongs_to_the_launch_it_was_read_under(store: StateStore) -> None:
    launch_a, launch_b = LaunchFingerprint.of(A.launch), LaunchFingerprint.of(B.launch)
    host = SimHost(UMA)
    start(make_orchestrator(host, store, [A]), "a-1")
    watch = CacheWatch(store, longest_gap_s=60)
    watch.note("a-1", reading(0.5), 0)
    watch.note("a-1", reading(0.5), 30 * NS)
    watch.note("a-1", reading(0.75), 40 * NS)
    first = store.cache_use("llm", launch_a)
    assert first is not None
    assert (first.peak_bytes, first.watched_ns) == (6 * GIB, 40 * NS)
    assert store.cache_use("llm", launch_b) is None
    start(make_orchestrator(SimHost(UMA), store, [B]), "b-1")
    watch.note("b-1", reading(0.25), 50 * NS)
    second = store.cache_use("llm", launch_b)
    assert second is not None
    assert (second.peak_bytes, second.watched_ns) == (2 * GIB, 0)
    assert store.cache_use("llm", launch_a) == first
    start(make_orchestrator(SimHost(UMA), store, [A]), "a-2")
    again = CacheWatch(store, longest_gap_s=60)
    again.note("a-2", reading(0.0, running=0), 100 * NS)
    again.note("a-2", reading(0.875), 130 * NS)
    back = store.cache_use("llm", launch_a)
    assert back is not None
    assert (back.peak_bytes, back.watched_ns) == (7 * GIB, 70 * NS)


def test_only_the_launches_kept_last_stay(store: StateStore) -> None:
    for number in range(3):
        store.keep_cache_use(used(numbered(number), "other"))
    for number in range(LAUNCHES_KEPT + 3):
        store.keep_cache_use(used(numbered(number)))
    kept = [n for n in range(LAUNCHES_KEPT + 3) if store.cache_use("llm", numbered(n))]
    assert kept == list(range(3, LAUNCHES_KEPT + 3))
    store.keep_cache_use(used(numbered(3), peak_bytes=2))
    store.keep_cache_use(used(numbered(100)))
    assert store.cache_use("llm", numbered(3)) is not None
    assert store.cache_use("llm", numbered(4)) is None
    assert all(store.cache_use("other", numbered(n)) for n in range(3))


def test_a_workload_without_a_known_launch_is_not_recorded(tmp_path: Path) -> None:
    path = tmp_path / DB_FILENAME
    with StateStore.create(path) as made:
        running(made)
    with contextlib.closing(sqlite3.connect(path)) as conn, conn:
        conn.execute("DELETE FROM workload_launches")
    with StateStore.open(path) as store:
        record = store.get_workload("llm-1")
        assert record is not None
        assert record.launch is None
        CacheWatch(store, longest_gap_s=60).note("llm-1", reading(0.5), 0)
    with contextlib.closing(sqlite3.connect(path)) as conn:
        assert conn.execute("SELECT COUNT(*) FROM cache_use").fetchone() == (0,)


def test_a_running_workload_keeps_the_launch_it_was_started_with(tmp_path: Path) -> None:
    path = tmp_path / DB_FILENAME
    host = SimHost(UMA)
    with StateStore.create(path) as made:
        start(make_orchestrator(host, made, [A]), "llm-1")

    async def scenario() -> None:
        orch, _ = await _recover(host, path, specs=[B])
        try:
            CacheWatch(orch.store, longest_gap_s=60).note("llm-1", reading(0.5), 0)
            record = orch.store.get_workload("llm-1")
            assert record is not None
            assert record.launch == LaunchFingerprint.of(A.launch)
            assert orch.store.cache_use("llm", LaunchFingerprint.of(A.launch)) is not None
            assert orch.store.cache_use("llm", LaunchFingerprint.of(B.launch)) is None
        finally:
            orch.store.close()

    asyncio.run(scenario())


@pytest.mark.parametrize(
    ("change", "value"),
    [
        ("UPDATE cache_use SET spec_name = ?", "not a name!"),
        ("UPDATE cache_use SET launch = ?", "z" * 64),
        ("UPDATE workload_launches SET launch = ?", "A" * 64),
    ],
)
def test_a_row_changed_by_hand_fails_the_store_closed(
    tmp_path: Path, change: str, value: str
) -> None:
    path = tmp_path / DB_FILENAME
    with StateStore.create(path) as made:
        running(made)
        made.keep_cache_use(used(LAUNCH_A))
    with contextlib.closing(sqlite3.connect(path)) as conn, conn:
        conn.execute(change, (value,))
    with pytest.raises(StateStoreCorrupt):
        StateStore.open(path)


def seen(**change: Any) -> list[Any]:
    given = {
        "size": 10 * GIB,
        "conversation": 3 * GIB,
        "peak": GIB // 4,
        "watched_s": 90_000.0,
        "busy_readings": 500,
        "least": GIB,
        "max_requests": 32,
        **change,
    }
    one = AdvisedWorkload("llm-1", "llm", {}, running=True, cache=SeenCache(**given))
    return [a for a in advise((), (one,)) if a.kind == "kv_cache"]


def test_a_cache_that_is_far_too_big_gets_a_smaller_one() -> None:
    (advice,) = seen()
    assert (advice.bytes, advice.suggested_bytes) == (10 * GIB, 4 * GIB)
    assert "--kv-cache-memory-bytes 4G" in advice.reason
    (hybrid,) = seen(least=6 * GIB)
    assert hybrid.suggested_bytes == 7 * GIB
    (busier,) = seen(peak=3 * GIB)
    assert busier.suggested_bytes == 6 * GIB


@pytest.mark.parametrize(
    "change",
    [
        {"watched_s": 3600.0},
        {"busy_readings": 3},
        {"peak": 5 * GIB},
        {"conversation": 9 * GIB},
        {"size": 4 * GIB},
    ],
)
def test_without_enough_to_go_by_or_to_gain_nothing_is_said(change: dict[str, Any]) -> None:
    assert seen(**change) == []


GREEDY = ["/usr/bin/true", "serve", "m", "--gpu-memory-utilization", "0.9"]


def test_the_demand_counts_what_the_victims_give_back(store: StateStore) -> None:
    host = SimHost(UMA, usage={"old": {"gpu0": 30 * GIB}})
    host.external["unified"] = 10 * GIB
    host.refresh()
    greedy = spec("vllm", {"gpu0": 8 * GIB}, launch={"argv": GREEDY})
    modest = spec("small", {"gpu0": 8 * GIB}, launch={"argv": [*GREEDY[:-1], "0.1"]})
    unset = spec("unset", {"gpu0": 8 * GIB}, launch={"argv": ["vllm", "serve", "m"]})
    source = {"kind": "vllm", "url": "http://127.0.0.1:9"}
    told = spec("told", {"gpu0": 8 * GIB}, metrics=source)
    other = spec("other", {"gpu0": 8 * GIB})
    on_host = spec("cpu", {"host": 8 * GIB}, launch={"argv": GREEDY})
    old = spec("old", {"gpu0": 40 * GIB})
    orch = make_orchestrator(host, store, [greedy, modest, on_host, old])

    async def scenario() -> None:
        await orch.sweep()
        assert orch.startup_warning(greedy) is None
        await orch.acquire("old", "agent", workload_id="old")
        await orch.sweep()
        warning = orch.startup_warning(greedy)
        assert warning is not None
        assert "115.2 GiB is free" in warning
        assert "88.0 GiB will be" in warning
        assert "68% or less" in warning
        assert orch.startup_warning(greedy, ["old"]) is None
        assert orch.startup_warning(modest) is None
        assert orch.startup_warning(other) is None
        for silent in (unset, told):
            warning = orch.startup_warning(silent)
            assert warning is not None
            assert "does not set --gpu-memory-utilization" in warning
            assert "117.8 GiB is free" in warning
        assert orch.startup_warning(on_host) is None

    asyncio.run(scenario())


def test_a_failed_start_names_the_demand_of_vllm(store: StateStore) -> None:
    host = SimHost(UMA)
    host.external["unified"] = 50 * GIB
    host.refresh()
    greedy = spec("vllm", {"gpu0": 8 * GIB}, launch={"argv": GREEDY})

    def dies(_: str, process: ProcessIdentity) -> bool:
        host.crash_process(process)
        return False

    orch = make_orchestrator(
        host, store, [greedy.model_copy(update={"startup_timeout_s": 5.0})], readiness=dies
    )

    async def scenario() -> None:
        await orch.sweep()
        with pytest.raises(StartFailed, match=r"exited before .* A likely cause: vLLM is told"):
            await orch.acquire("vllm", "agent", workload_id="vllm")

    asyncio.run(scenario())


class Talkative(SimHost):
    def output(self, _: ProcessIdentity) -> str | None:
        return "ValueError: max_num_seqs (256) exceeds the blocks"


@pytest.mark.parametrize("broken", [False, True])
def test_a_failed_start_keeps_what_was_printed(
    store: StateStore, tmp_path: Path, broken: bool
) -> None:
    host = Talkative(UMA)

    def dies(_: str, process: ProcessIdentity) -> bool:
        host.crash_process(process)
        return False

    profile_ = spec("llm", {"host": GIB}, startup_timeout_s=5.0)
    orch = make_orchestrator(host, store, [profile_], readiness=dies)
    missing = tmp_path / "missing"
    orch.keep_output = partial(keep, missing if broken else tmp_path)

    async def scenario() -> None:
        with pytest.raises(StartFailed) as failed:
            await orch.acquire("llm", "agent", workload_id="llm")
        said = str(failed.value)
        assert "max_num_seqs" not in said
        assert ("failed-starts/llm.log in the state directory" in said) is not broken

    asyncio.run(scenario())
    if not broken:
        kept = tmp_path / "failed-starts" / "llm.log"
        assert "exceeds the blocks" in kept.read_text()
        assert os.name == "nt" or kept.stat().st_mode & 0o077 == 0


@pytest.mark.parametrize("warning", [None, "not enough is free"])
def test_a_plan_names_the_warning_only_if_there_is_one(warning: str | None) -> None:
    plan = PlanResponse(
        workload="llm",
        feasible=True,
        needs_eviction=False,
        victims=(),
        reasons=(),
        pools=(),
        summary="",
        startup_warning=warning,
    )
    assert plan.model_dump(mode="json").get("startup_warning", "absent") == (warning or "absent")


def test_only_the_end_of_the_last_output_is_kept(tmp_path: Path) -> None:
    keep(tmp_path, "llm", "old")
    keep(tmp_path, "llm", "x" * 400_000 + "the reason")
    (kept,) = (tmp_path / "failed-starts").iterdir()
    assert kept.stat().st_size == 256 * 1024
    assert kept.read_text().endswith("the reason")


@pytest.mark.skipif(NODE is None, reason="needs Node.js to run the GUI script")
@pytest.mark.parametrize("warning", [None, "vLLM wants 97.3 GiB"])
def test_the_dashboard_asks_before_a_start_that_may_fail(
    tmp_path: Path, warning: str | None
) -> None:
    plan = {"feasible": True, "victims": [], "summary": "", "startup_warning": warning}
    result = show(
        tmp_path,
        about={"access": "control"},
        profiles=[profile("big")],
        replies=[[200, plan], [201, {"workload_id": "big-1", "evicted": []}]],
        steps=[["press", "start:big"]],
    )
    dialog = result["seen"][-1]["dialog"]
    assert dialog["open"] is (warning is not None)
    if warning:
        assert warning in dialog["text"]
        assert not [call for call in result["calls"] if call["path"] == "leases"]
