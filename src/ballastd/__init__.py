"""ballastd: agent-first local AI resource manager.

A single-host daemon that admits, leases, evicts and verifies release of
memory-heavy local workloads across unified and split memory pools. It holds
memory reservations for external work, and serves an HTTP API, an MCP server
and the ``ballast`` CLI.
"""

from __future__ import annotations

__all__ = ["__version__"]

__version__ = "0.6.1.dev0"
