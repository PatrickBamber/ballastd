"""Load ``ballastd_coord`` modules from ``packages/coord/src`` for root-suite tests.

Keeps ``packages/coord`` decoupled from the root package's dev dependencies
while letting Hypothesis tests in ``tests/`` exercise ``bcoord`` config and CLI.
"""

from __future__ import annotations

import importlib
import sys
from pathlib import Path
from types import ModuleType

_COORD_SRC = Path(__file__).resolve().parent.parent / "packages" / "coord" / "src"


def load_coord_module(name: str) -> ModuleType:
    """Import ``ballastd_coord.<name>`` from the workspace source tree."""
    src_str = str(_COORD_SRC)
    if src_str not in sys.path:
        sys.path.insert(0, src_str)
    return importlib.import_module(f"ballastd_coord.{name}")
