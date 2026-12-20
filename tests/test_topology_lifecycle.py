from __future__ import annotations

from typing import Any

import pytest
from hypothesis import given
from hypothesis import strategies as st
from pydantic import ValidationError

from ballastd.errors import InvalidTransition, UnknownDomain, UnknownPool
from ballastd.lifecycle import (
    CHARGED_STATES,
    TERMINAL_STATES,
    TRANSITIONS,
    WorkloadState,
    check_transition,
    require_state,
)
from ballastd.topology import PoolKind, Topology
from tests.helpers import GIB, SPLIT, UMA

S = WorkloadState


def _pool(pool_id: str, kind: str, **extra: object) -> dict[str, object]:
    return {"id": pool_id, "kind": kind, "capacity_bytes": 2, "floor_bytes": 1, **extra}


class TestTopology:
    def test_uma_maps_host_and_gpu_to_one_pool(self) -> None:
        assert UMA.is_unified
        assert UMA.pool_of("host") == UMA.pool_of("gpu0") == "unified"

    def test_split_maps_domains_to_separate_pools(self) -> None:
        assert not SPLIT.is_unified
        assert SPLIT.pool_of("host") == "ram"
        assert SPLIT.pool_of("gpu0") == "gpu0-vram"
        assert SPLIT.pool_of("gpu1-gtt") == "ram"
        assert SPLIT.pool("gpu1-vram").kind is PoolKind.VRAM

    def test_aggregate_by_pool(self) -> None:
        assert UMA.aggregate_by_pool({"host": 1, "gpu0": 2}) == {"unified": 3}
        assert SPLIT.aggregate_by_pool({"host": 1, "gpu1-gtt": 2, "gpu0": 4}) == {
            "ram": 3,
            "gpu0-vram": 4,
        }

    def test_unknown_lookups_raise(self) -> None:
        with pytest.raises(UnknownDomain):
            UMA.pool_of("gpu9")
        with pytest.raises(UnknownPool):
            UMA.pool("vram")

    @pytest.mark.parametrize(
        ("pools", "domains"),
        [
            # domain points at a missing pool
            (
                [_pool("u", "unified")],
                [("host", "host", "x")],
            ),
            # device domain cannot map to host RAM
            (
                [_pool("r", "ram")],
                [("gpu0", "device", "r")],
            ),
            # host domain cannot map to VRAM
            (
                [
                    _pool("r", "ram"),
                    {
                        "id": "v",
                        "kind": "vram",
                        "capacity_bytes": 2,
                        "floor_bytes": 1,
                        "device": "nvidia:0",
                    },
                ],
                [("host", "host", "v")],
            ),
            # unified and ram pools together
            (
                [
                    _pool("u", "unified"),
                    _pool("r", "ram"),
                ],
                [("host", "host", "u")],
            ),
            # vram pool without a device
            (
                [_pool("v", "vram")],
                [("gpu0", "device", "v")],
            ),
            # duplicate pool ids
            (
                [
                    _pool("u", "unified"),
                    _pool("u", "unified"),
                ],
                [("host", "host", "u")],
            ),
            # duplicate domain ids
            (
                [_pool("u", "unified")],
                [("host", "host", "u"), ("host", "host", "u")],
            ),
            # unknown pool kind
            (
                [_pool("u", "hbm")],
                [("host", "host", "u")],
            ),
        ],
    )
    def test_invalid_topologies_rejected(
        self, pools: list[dict[str, Any]], domains: list[tuple[str, str, str]]
    ) -> None:
        with pytest.raises(ValidationError):
            Topology.model_validate(
                {
                    "pools": pools,
                    "domains": [{"id": i, "kind": k, "pool": p} for i, k, p in domains],
                }
            )

    def test_negative_capacity_rejected(self) -> None:
        with pytest.raises(ValidationError):
            Topology.unified(capacity_bytes=-GIB, floor_bytes=0)

    @pytest.mark.parametrize(("capacity", "floor"), [(0, 0), (GIB, GIB), (GIB, GIB + 1)])
    def test_capacity_and_floor_bounds(self, capacity: int, floor: int) -> None:
        with pytest.raises(ValidationError):
            Topology.unified(capacity_bytes=capacity, floor_bytes=floor)

    def test_floor_is_required(self) -> None:
        with pytest.raises(ValidationError, match="floor_bytes"):
            Topology.model_validate(
                {
                    "pools": [{"id": "u", "kind": "unified", "capacity_bytes": 2}],
                    "domains": [{"id": "host", "kind": "host", "pool": "u"}],
                }
            )

    @pytest.mark.parametrize("alias", ["nvidia:0", "NVIDIA:0", " nvidia:0"])
    def test_duplicate_physical_device_rejected(self, alias: str) -> None:
        # P1-07 (Astra) / Gemini #9: one GPU must not be accounted as two pools.
        with pytest.raises(ValidationError, match="same physical device"):
            Topology.split(
                ram_bytes=100,
                ram_floor_bytes=1,
                vram={"gpu0": ("nvidia:0", 80, 1), "gpu1": (alias, 80, 1)},
            )

    def test_gtt_domain_keeps_its_device(self) -> None:
        gtt = next(d for d in SPLIT.domains if d.id == "gpu1-gtt")
        assert gtt.device == "amd:0"
        assert SPLIT.pool("ram").floor_bytes == 2 * GIB


class TestLifecycle:
    def test_terminal_states_have_no_exits(self) -> None:
        for s in TERMINAL_STATES:
            assert TRANSITIONS[s] == frozenset()

    def test_every_state_has_a_transition_table_entry(self) -> None:
        assert set(TRANSITIONS) == set(WorkloadState)

    def test_starting_reachable_only_from_reserved(self) -> None:
        sources = {s for s, dsts in TRANSITIONS.items() if S.STARTING in dsts}
        assert sources == {S.RESERVED}

    def test_reserved_reachable_only_from_gated_states(self) -> None:
        sources = {s for s, dsts in TRANSITIONS.items() if S.RESERVED in dsts}
        assert sources == {S.PENDING, S.EVICTING}

    @pytest.mark.parametrize("raw", ["starting", "pending", 1, None])
    def test_raw_values_rejected(self, raw: object) -> None:
        # P0-03 (Astra): "starting" == WorkloadState.STARTING must not pass.
        with pytest.raises(TypeError):
            check_transition(S.RESERVED, raw)  # type: ignore[arg-type]
        with pytest.raises(TypeError):
            require_state(raw)

    def test_charged_states_cannot_return_to_uncharged_non_terminal(self) -> None:
        for s in CHARGED_STATES:
            assert TRANSITIONS[s] <= CHARGED_STATES | TERMINAL_STATES

    def test_every_non_terminal_state_can_fail(self) -> None:
        for s in set(WorkloadState) - TERMINAL_STATES:
            assert S.FAILED in TRANSITIONS[s]

    @given(st.sampled_from(list(WorkloadState)), st.sampled_from(list(WorkloadState)))
    def test_check_transition_agrees_with_table(
        self, src: WorkloadState, dst: WorkloadState
    ) -> None:
        if dst in TRANSITIONS[src]:
            check_transition(src, dst)
        else:
            with pytest.raises(InvalidTransition):
                check_transition(src, dst)
