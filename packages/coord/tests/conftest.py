"""``test_bcoord.py`` needs POSIX; ``test_windows.py`` runs the real command on Windows."""

from __future__ import annotations

import sys

collect_ignore = ["test_bcoord.py"] if sys.platform == "win32" else []
