"""``test_bcoord.py`` and ``test_jobs.py`` need POSIX; ``test_windows.py`` also runs on Windows."""

from __future__ import annotations

import sys

collect_ignore = ["test_bcoord.py", "test_jobs.py"] if sys.platform == "win32" else []
