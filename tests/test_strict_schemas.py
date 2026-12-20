"""Strict validation: unknown fields and invalid numbers are rejected loudly."""

from __future__ import annotations

import json
import math
from typing import Any

import pytest
from hypothesis import given
from hypothesis import strategies as st
from pydantic import BaseModel, ValidationError

import ballastd.api.schemas as api
import ballastd.probes.protocol as probes
import ballastd.store.sqlite as store
from ballastd import config, lease, topology, workload
from ballastd.api.schemas import AcquireRequest, ReleaseRequest
from ballastd.config import DaemonConfig
from ballastd.drivers.protocol import ExitStatus
from ballastd.strict import MAX_BYTES, StrictModel
from ballastd.workload import LaunchSpec, WorkloadSpec

GIB = 2**30

_MODULES = (api, config, lease, probes, store, topology, workload)


def _all_models() -> list[type[BaseModel]]:
    found: set[type[BaseModel]] = {ExitStatus}
    for mod in _MODULES:
        for obj in vars(mod).values():
            if isinstance(obj, type) and issubclass(obj, BaseModel) and obj is not StrictModel:
                found.add(obj)
    return sorted(found, key=lambda m: m.__qualname__)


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
                        "pools": [{"id": "u", "kind": "unified", "capacity_bytes": 1}],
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
        [(0, 0), (1, 1), ("512MiB", 512 * 2**20), ("16GiB", 16 * GIB), ("7 B", 7)],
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
    @pytest.mark.parametrize("value", [0, -1, math.nan, math.inf, "30", True])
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

    def test_relative_cwd_rejected(self) -> None:
        with pytest.raises(ValidationError):
            LaunchSpec.model_validate({"argv": ["x"], "cwd": "relative/dir"})

    def test_models_are_immutable(self) -> None:
        spec = LaunchSpec.model_validate({"argv": ["x"]})
        with pytest.raises(ValidationError):
            spec.argv = ("y",)  # type: ignore[misc]


class TestIdentifiers:
    @pytest.mark.parametrize("bad", ["", "Upper", "has space", "-lead", "x" * 64, 7])
    def test_bad_identifiers_rejected(self, bad: object) -> None:
        with pytest.raises(ValidationError):
            AcquireRequest.model_validate({"workload": bad, "owner": "a"})
