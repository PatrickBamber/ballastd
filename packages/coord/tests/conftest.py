"""``test_bcoord.py``, ``test_contract.py`` and ``test_jobs.py`` need POSIX; ``test_windows.py``
also runs on Windows."""

from __future__ import annotations

import sys
from typing import Final

collect_ignore = (
    ["test_bcoord.py", "test_contract.py", "test_jobs.py"] if sys.platform == "win32" else []
)

OLD_JOBS: Final = """\
[jobs]
keep_s = 259200
keep_finished = 200
active = 32
output = "8M"
shown = "64K"
wait_s = 60
grace_s = 10
end_leftovers = true
thread_env = "T3CODE_THREAD_ID"
wake = false
wake_command = "t3 thread send {thread} {message}"
notify = ""
webhook = ""
webhook_remote = false
notify_attempts = 3
notify_timeout_s = 20
notify_pause_s = 2
"""
"""What ``bcoord enable`` of an earlier build wrote. Frozen: never update it."""
