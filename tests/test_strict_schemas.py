"""Strict validation: unknown fields and invalid numbers are rejected loudly."""

from __future__ import annotations

import json
import math
from typing import Any, ClassVar

import pytest
from hypothesis import given
from hypothesis import strategies as st
from pydantic import BaseModel, ValidationError

import ballastd.api.schemas as api
import ballastd.drivers.protocol as drivers
import ballastd.probes.protocol as probes
import ballastd.store.sqlite as store
from ballastd import config, lease, topology, workload
from ballastd.api.schemas import AcquireRequest, ErrorResponse, PoolHeadroomView, ReleaseRequest
from ballastd.config import DaemonConfig
from ballastd.strict import MAX_BYTES, StrictModel
from ballastd.workload import LaunchSpec, WorkloadSpec

GIB = 2**30

_MODULES = (api, config, drivers, lease, probes, store, topology, workload)


def _all_models() -> list[type[BaseModel]]:
    found: set[type[BaseModel]] = set()
    for mod in _MODULES:
        for obj in vars(mod).values():
            if isinstance(obj, type) and issubclass(obj, BaseModel) and obj is not StrictModel:
                found.add(obj)
    return sorted(found, key=lambda m: m.__qualname__)


def test_pool_view_accepts_payloads_from_before_0_2_0() -> None:
    old = {
        "pool": "unified",
        "kind": "unified",
        "floor_bytes": 4 * GIB,
        "observed_available_bytes": 50 * GIB,
        "release_credit_bytes": 0,
        "debt_bytes": 2 * GIB,
        "headroom_bytes": 36 * GIB,
        "reserved_bytes": 12 * GIB,
    }
    view = PoolHeadroomView.model_validate(old)
    assert view.headroom_bytes == 36 * GIB
    assert view.capacity_bytes is None
    assert view.observed_headroom_bytes is None
    assert view.admissible_bytes is None


@pytest.mark.parametrize("model", _all_models(), ids=lambda m: m.__qualname__)
def test_every_model_is_strict(model: type[BaseModel]) -> None:
    assert issubclass(model, StrictModel)
    assert model.model_config.get("extra") == "forbid"
    assert model.model_config.get("allow_inf_nan") is False


def _spec(**overrides: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "name": "llama-70b",
        "launch": {"argv": ["/usr/bin/llama-server", "--port", "8081"]},
        "charges": {"gpu0": "40GiB", "host": 4 * GIB},
    }
    base.update(overrides)
    return base


class TestUnknownFields:
    @pytest.mark.parametrize("field", ["dryRun", "estimated_gb", "dry_run", "Charges"])
    def test_api_request_rejects_unknown_field(self, field: str) -> None:
        payload = {"workload": "llama-70b", "owner": "agent-1", field: 1}
        with pytest.raises(ValidationError) as exc:
            AcquireRequest.model_validate_json(json.dumps(payload))
        assert exc.value.errors()[0]["type"] == "extra_forbidden"

    def test_nested_unknown_field_rejected(self) -> None:
        with pytest.raises(ValidationError):
            WorkloadSpec.model_validate(_spec(launch={"argv": ["x"], "shell": True}))

    def test_config_rejects_unknown_top_level_key(self) -> None:
        with pytest.raises(ValidationError):
            DaemonConfig.model_validate(
                {
                    "state_dir": "state",
                    "topology": {
                        "pools": [
                            {"id": "u", "kind": "unified", "capacity_bytes": 2, "floor_bytes": 1}
                        ],
                        "domains": [{"id": "host", "kind": "host", "pool": "u"}],
                    },
                    "estimated_gb": 3,
                }
            )

    @given(st.text(min_size=1, max_size=20))
    def test_any_unknown_key_rejected(self, key: str) -> None:
        if key in ReleaseRequest.model_fields:
            return
        with pytest.raises(ValidationError):
            ReleaseRequest.model_validate({"lease_id": "l1", "owner": "a", key: None})


class TestByteValues:
    @pytest.mark.parametrize(
        "value",
        [
            -1,
            1.0,
            40.5,
            True,
            False,
            math.nan,
            math.inf,
            -math.inf,
            "nan",
            "inf",
            "1e9",
            "1.5GiB",
            "12345",
            " 16GiB",
            "16GiB\n",
            "16 GiB",
            "16GB",
            "-1GiB",
            "",
            None,
            [1],
            MAX_BYTES + 1,
        ],
    )
    def test_invalid_charge_rejected(self, value: object) -> None:
        with pytest.raises(ValidationError):
            WorkloadSpec.model_validate(_spec(charges={"gpu0": value}))

    @pytest.mark.parametrize(
        ("value", "expected"),
        [(0, 0), (1, 1), ("512MiB", 512 * 2**20), ("16GiB", 16 * GIB), ("7B", 7)],
    )
    def test_valid_charge_accepted(self, value: object, expected: int) -> None:
        assert WorkloadSpec.model_validate(_spec(charges={"gpu0": value})).charges == {
            "gpu0": expected
        }

    @pytest.mark.parametrize("raw", ["NaN", "Infinity", "-Infinity", "1.0", "-5", "true"])
    def test_json_numbers_rejected(self, raw: str) -> None:
        doc = '{"name":"w","launch":{"argv":["x"]},"charges":{"gpu0":%s}}' % raw  # noqa: UP031
        with pytest.raises(ValidationError):
            WorkloadSpec.model_validate_json(doc)

    @given(st.integers(min_value=0, max_value=MAX_BYTES))
    def test_all_in_range_ints_accepted(self, n: int) -> None:
        assert WorkloadSpec.model_validate(_spec(charges={"gpu0": n})).charges["gpu0"] == n

    @given(st.floats(allow_nan=True, allow_infinity=True))
    def test_floats_never_accepted_as_bytes(self, f: float) -> None:
        with pytest.raises(ValidationError):
            WorkloadSpec.model_validate(_spec(charges={"gpu0": f}))


class TestDurations:
    @pytest.mark.parametrize("value", [0, -1, 1e-10, 0.0009, math.nan, math.inf, "30", True])
    def test_invalid_durations_rejected(self, value: object) -> None:
        with pytest.raises(ValidationError):
            AcquireRequest.model_validate({"workload": "w", "owner": "a", "ttl_s": value})

    def test_json_nan_duration_rejected(self) -> None:
        with pytest.raises(ValidationError):
            AcquireRequest.model_validate_json('{"workload":"w","owner":"a","ttl_s":NaN}')


class TestLaunchSpec:
    def test_shell_string_rejected(self) -> None:
        with pytest.raises(ValidationError, match="shell command strings"):
            LaunchSpec.model_validate({"argv": "python -m server --port 8080"})

    @pytest.mark.parametrize(
        "argv", [[], [""], ["ok", 3], ["a\x00b"], {"a", "b"}, ("x" for _ in range(1))]
    )
    def test_bad_argv_rejected(self, argv: object) -> None:
        with pytest.raises(ValidationError):
            LaunchSpec.model_validate({"argv": argv})

    @pytest.mark.parametrize("env", [{"1BAD": "x"}, {"A=B": "x"}, {"OK": 1}, {"OK": "a\x00"}])
    def test_bad_env_rejected(self, env: object) -> None:
        with pytest.raises(ValidationError):
            LaunchSpec.model_validate({"argv": ["x"], "env": env})

    @pytest.mark.parametrize("cwd", ["relative/dir", "/tmp/\x00bad", "/a\nb"])
    def test_bad_cwd_rejected(self, cwd: str) -> None:
        with pytest.raises(ValidationError):
            LaunchSpec.model_validate({"argv": ["x"], "cwd": cwd})

    def test_models_are_immutable(self) -> None:
        spec = LaunchSpec.model_validate({"argv": ["x"]})
        with pytest.raises(ValidationError):
            spec.argv = ("y",)  # type: ignore[misc]

    def test_nested_mappings_are_immutable(self) -> None:
        # P2-02 (Astra) / Gemini #8: frozen models must not expose mutable dicts.
        spec = WorkloadSpec.model_validate(_spec(launch={"argv": ["x"], "env": {"A": "1"}}))
        with pytest.raises(TypeError):
            spec.charges["gpu0"] = -999  # type: ignore[index]
        with pytest.raises(TypeError):
            spec.launch.env["BAD=KEY"] = "\x00"  # type: ignore[index]
        with pytest.raises(TypeError):
            spec.charges.clear()  # type: ignore[attr-defined]
        assert spec.model_dump()["charges"] == {"gpu0": 40 * GIB, "host": 4 * GIB}


class TestIdentifiers:
    @pytest.mark.parametrize("bad", ["", "Upper", "has space", "-lead", "x" * 64, 7])
    def test_bad_identifiers_rejected(self, bad: object) -> None:
        with pytest.raises(ValidationError):
            AcquireRequest.model_validate({"workload": bad, "owner": "a"})


class TestNoBytesCoercion:
    """Gemini #8: bytes never silently become strings or enum members."""

    def test_error_message_rejects_bytes(self) -> None:
        with pytest.raises(ValidationError):
            ErrorResponse.model_validate({"code": "e", "message": b"hi"})

    def test_enum_rejects_bytes(self) -> None:
        with pytest.raises(ValidationError):
            topology.MemoryPool.model_validate(
                {"id": "u", "kind": b"unified", "capacity_bytes": 2, "floor_bytes": 1}
            )


class TestPaths:
    """Gemini #7: blank or control-character paths and hosts are rejected."""

    _TOPO: ClassVar[dict[str, Any]] = {
        "pools": [{"id": "u", "kind": "unified", "capacity_bytes": 2, "floor_bytes": 1}],
        "domains": [{"id": "host", "kind": "host", "pool": "u"}],
    }

    @pytest.mark.parametrize("state_dir", ["", "   ", "state\x00", "a\nb"])
    def test_bad_state_dir_rejected(self, state_dir: str) -> None:
        with pytest.raises(ValidationError):
            DaemonConfig.model_validate({"state_dir": state_dir, "topology": self._TOPO})

    @pytest.mark.parametrize("host", ["", "   ", " 127.0.0.1", "local host", "h\x00"])
    def test_bad_host_rejected(self, host: str) -> None:
        with pytest.raises(ValidationError):
            DaemonConfig.model_validate(
                {"state_dir": "s", "topology": self._TOPO, "api": {"host": host}}
            )


_NONSTANDARD = {"ge", "le", "gt", "lt"}


def _walk(node: object) -> list[dict[str, Any]]:
    found: list[dict[str, Any]] = []
    if isinstance(node, dict):
        found.append(node)
        for v in node.values():
            found.extend(_walk(v))
    elif isinstance(node, list):
        for v in node:
            found.extend(_walk(v))
    return found


@pytest.mark.parametrize("model", _all_models(), ids=lambda m: m.__qualname__)
def test_json_schema_uses_standard_keywords(model: type[BaseModel]) -> None:
    """Gemini #5: OpenAPI/MCP schemas must use minimum/maximum/minItems/minProperties."""
    schema = model.model_json_schema()
    for node in _walk(schema):
        assert not (_NONSTANDARD & node.keys()), (model.__qualname__, node)
        if node.get("type") == "array":
            assert "minLength" not in node, (model.__qualname__, node)
        if node.get("type") == "object":
            assert "minLength" not in node, (model.__qualname__, node)


def test_byte_count_schema_bounds() -> None:
    charges = WorkloadSpec.model_json_schema()["properties"]["charges"]
    assert charges["minProperties"] == 1
    value = next(iter(charges["patternProperties"].values()))
    assert (value["minimum"], value["maximum"]) == (0, MAX_BYTES)
    argv = LaunchSpec.model_json_schema()["properties"]["argv"]
    assert argv["minItems"] == 1


def test_json_round_trip() -> None:
    spec = WorkloadSpec.model_validate(_spec(launch={"argv": ["x"], "env": {"A": "1"}}))
    assert WorkloadSpec.model_validate_json(spec.model_dump_json()) == spec
