"""Shared strict-validation primitives.

Every Pydantic model in ballastd derives from :class:`StrictModel`, which
forbids unknown fields (so typos such as ``dryRun`` or ``estimated_gb`` fail
loudly), rejects NaN/inf and is immutable.

Scalars use explicitly strict annotated types below instead of relying on
Pydantic's lax coercion: integers never come from floats, booleans or numeric
strings, and memory is always an integer number of bytes.
"""

from __future__ import annotations

import re
from typing import Annotated

from pydantic import BaseModel, BeforeValidator, ConfigDict, Field, StringConstraints
from pydantic.types import Strict

__all__ = [
    "MAX_BYTES",
    "ByteCount",
    "Identifier",
    "NonEmptyStr",
    "PositiveSeconds",
    "SignedBytes",
    "StrictModel",
    "TimestampNs",
    "parse_byte_quantity",
    "require_sequence",
]

#: Upper bound for any byte quantity: fits a signed 64-bit SQLite INTEGER.
MAX_BYTES = 2**63 - 1

_UNITS: dict[str, int] = {
    "B": 1,
    "KiB": 2**10,
    "MiB": 2**20,
    "GiB": 2**30,
    "TiB": 2**40,
    "PiB": 2**50,
}
_QUANTITY_RE = re.compile(r"^(?P<n>[0-9]+)\s*(?P<unit>B|KiB|MiB|GiB|TiB|PiB)?$")


def parse_byte_quantity(value: object) -> object:
    """Normalise a byte quantity to ``int``.

    Accepts a non-boolean ``int`` or a string of the form ``"<digits>[unit]"``
    with a binary (IEC) unit, e.g. ``"16GiB"``. Floats, booleans, fractional or
    decimal-unit strings, exponents, NaN and inf are rejected: memory accounting
    is exact integer bytes. Range checks are applied afterwards by ``Field``.
    """
    if isinstance(value, bool):
        raise ValueError("byte quantities must be integers, not booleans")
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        raise ValueError("byte quantities must be integer bytes, not floats")
    if isinstance(value, str):
        match = _QUANTITY_RE.fullmatch(value.strip())
        if match is None:
            raise ValueError(
                f"byte quantity strings must be '<integer>[B|KiB|MiB|GiB|TiB|PiB]', got {value!r}"
            )
        return int(match["n"]) * _UNITS[match["unit"] or "B"]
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
    int,
    BeforeValidator(parse_byte_quantity),
    Strict(),
    Field(ge=0, le=MAX_BYTES),
]

#: Signed integer bytes, used only for *outputs* such as headroom (may be negative).
SignedBytes = Annotated[int, Strict(), Field(ge=-MAX_BYTES, le=MAX_BYTES)]

#: Stable identifier for pools, domains, workloads, owners and leases.
Identifier = Annotated[
    str,
    Strict(),
    StringConstraints(pattern=r"^[a-z0-9][a-z0-9._:-]{0,62}$"),
]

NonEmptyStr = Annotated[str, Strict(), StringConstraints(min_length=1)]

#: A finite, strictly positive duration in seconds (ints accepted, bools not).
PositiveSeconds = Annotated[float, Strict(), Field(gt=0, le=10 * 365 * 24 * 3600)]

#: A non-negative integer timestamp in nanoseconds (monotonic or wall, per field docs).
TimestampNs = Annotated[int, Strict(), Field(ge=0, le=MAX_BYTES)]
