"""Shared strict-validation primitives.

Every Pydantic model in ballastd derives from :class:`StrictModel`, which
forbids unknown fields (so typos such as ``dryRun`` or ``estimated_gb`` fail
loudly), rejects NaN/inf and is immutable, including nested mappings, which
are frozen into :class:`FrozenDict`.

Scalars use explicitly strict annotated types below instead of relying on
Pydantic's lax coercion: integers never come from floats, booleans or bare
numeric strings, and memory is always an integer number of bytes. A byte
quantity may be written as a string only with an explicit IEC unit
(``"16GiB"``).

Constraint metadata (``Field``) is always attached to the inner type and the
``BeforeValidator`` wraps it from outside, so generated JSON Schema (OpenAPI,
MCP tool schemas) uses standard ``minimum``/``maximum``/``minItems`` keywords.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterable, Mapping
from enum import Enum
from typing import Annotated, Any, NoReturn, TypeVar

from pydantic import (
    AfterValidator,
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    StringConstraints,
)
from pydantic.types import Strict

__all__ = [
    "MAX_BYTES",
    "MIN_SECONDS",
    "ByteCount",
    "FrozenDict",
    "FrozenMap",
    "Identifier",
    "NonEmptyFrozenMap",
    "NonEmptyStr",
    "PositiveByteCount",
    "PositiveSeconds",
    "SafeText",
    "SignedBytes",
    "StrictModel",
    "TimestampNs",
    "enum_input",
    "freeze_mapping",
    "parse_byte_quantity",
    "require_sequence",
]

#: Upper bound for any byte quantity or timestamp: a signed 64-bit SQLite INTEGER.
MAX_BYTES = 2**63 - 1

#: Smallest accepted duration: 1 ms. Anything smaller is a configuration error and
#: could round to a zero-length timer.
MIN_SECONDS = 1e-3

_UNITS: dict[str, int] = {
    "B": 1,
    "KiB": 2**10,
    "MiB": 2**20,
    "GiB": 2**30,
    "TiB": 2**40,
    "PiB": 2**50,
}
_QUANTITY_RE = re.compile(r"[0-9]+(?:B|KiB|MiB|GiB|TiB|PiB)")
_SPLIT_RE = re.compile(r"(?P<n>[0-9]+)(?P<unit>[A-Za-z]+)")

K = TypeVar("K")
V = TypeVar("V")


def parse_byte_quantity(value: object) -> object:
    """Normalise a byte quantity to ``int``.

    Accepts a non-boolean ``int`` or a string ``"<digits><unit>"`` with a binary
    (IEC) unit and no whitespace, e.g. ``"16GiB"`` or ``"512B"``. Bare numeric
    strings, floats, booleans, fractional or decimal-unit strings, exponents,
    NaN and inf are rejected. Range checks are applied afterwards by ``Field``.
    """
    if isinstance(value, bool):
        raise ValueError("byte quantities must be integers, not booleans")
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        raise ValueError("byte quantities must be integer bytes, not floats")
    if isinstance(value, str):
        if _QUANTITY_RE.fullmatch(value) is None:
            raise ValueError(
                "byte quantity strings must be '<integer><unit>' with unit "
                f"B|KiB|MiB|GiB|TiB|PiB and no whitespace, got {value!r}"
            )
        match = _SPLIT_RE.fullmatch(value)
        assert match is not None  # noqa: S101 - guaranteed by _QUANTITY_RE
        return int(match["n"]) * _UNITS[match["unit"]]
    return value  # let the strict int validator produce the type error


def require_sequence(value: object) -> object:
    """Accept only ordered sequences (list/tuple) for tuple-typed fields.

    Pydantic's lax tuple validation also accepts sets and generators, whose
    order is undefined; ordered fields (argv, pools) must not accept those. A
    bare string is rejected explicitly: it is never a valid sequence here.
    """
    if isinstance(value, str | bytes):
        raise ValueError("expected a list, not a string")
    if isinstance(value, list | tuple):
        return tuple(value)
    raise ValueError(f"expected a list, got {type(value).__name__}")


class FrozenDict(dict[K, V]):
    """A ``dict`` that refuses mutation; serialises like a plain dict."""

    __slots__ = ()

    def _immutable(self, *_: object, **__: object) -> NoReturn:
        raise TypeError("FrozenDict is immutable")

    __setitem__ = _immutable
    __delitem__ = _immutable
    clear = _immutable
    pop = _immutable
    popitem = _immutable
    setdefault = _immutable
    update = _immutable
    __ior__ = _immutable

    def __hash__(self) -> int:  # type: ignore[override]
        return hash(frozenset(self.items()))

    def __reduce__(self) -> tuple[Callable[..., Any], tuple[Iterable[tuple[K, V]]]]:
        return (FrozenDict, (list(self.items()),))


def freeze_mapping(value: Mapping[K, V]) -> Mapping[K, V]:
    return value if isinstance(value, FrozenDict) else FrozenDict(value)


def enum_input(value: object) -> object:
    """``BeforeValidator`` for lax enum fields: only members or ``str`` values, never bytes."""
    if isinstance(value, Enum | str):
        return value
    raise ValueError(f"expected a string enum value, got {type(value).__name__}")


class StrictModel(BaseModel):
    """Base for every ballastd model: unknown fields rejected, immutable, finite."""

    model_config = ConfigDict(
        extra="forbid",
        frozen=True,
        allow_inf_nan=False,
        validate_default=True,
        validate_assignment=True,
        revalidate_instances="always",
        str_strip_whitespace=False,
        use_enum_values=False,
    )


# -- scalar types --------------------------------------------------------------

#: Non-negative integer bytes; accepts ints or IEC strings such as ``"16GiB"``.
ByteCount = Annotated[
    Annotated[int, Strict(), Field(ge=0, le=MAX_BYTES)],
    BeforeValidator(parse_byte_quantity),
]

#: Strictly positive integer bytes (e.g. pool capacity).
PositiveByteCount = Annotated[
    Annotated[int, Strict(), Field(gt=0, le=MAX_BYTES)],
    BeforeValidator(parse_byte_quantity),
]

#: Signed integer bytes, used only for *outputs* such as headroom (may be negative).
SignedBytes = Annotated[int, Strict(), Field(ge=-MAX_BYTES, le=MAX_BYTES)]

#: Stable identifier for pools, domains, workloads, owners and leases.
Identifier = Annotated[
    str,
    Strict(),
    StringConstraints(pattern=r"^[a-z0-9][a-z0-9._:-]{0,62}$"),
]

#: Non-blank text without control characters (NUL, newline, ...).
SafeText = Annotated[
    str,
    Strict(),
    StringConstraints(
        min_length=1, pattern=r"^[^\x00-\x1f\x7f]*[^\x00-\x20\x7f][^\x00-\x1f\x7f]*$"
    ),
]

NonEmptyStr = Annotated[str, Strict(), StringConstraints(min_length=1)]

#: A finite duration in seconds, at least 1 ms (ints accepted, bools not).
PositiveSeconds = Annotated[float, Strict(), Field(ge=MIN_SECONDS, le=10 * 365 * 24 * 3600)]

#: A non-negative integer timestamp in nanoseconds (monotonic or wall, per field docs).
TimestampNs = Annotated[int, Strict(), Field(ge=0, le=MAX_BYTES)]


#: Immutable mapping field: validated like a dict, stored as a :class:`FrozenDict`.
FrozenMap = Annotated[Mapping[K, V], AfterValidator(freeze_mapping)]

#: As :data:`FrozenMap`, requiring at least one entry (``minProperties: 1``).
NonEmptyFrozenMap = Annotated[
    Annotated[Mapping[K, V], Field(min_length=1)], AfterValidator(freeze_mapping)
]
