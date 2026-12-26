"""``python -m ballastd.bench.worker``: one benchmark in a process of its own.

A daemon starts it, so that measuring neither slows its event loop nor is slowed by it. The job
comes on standard input; the result, or the error, goes to standard output as JSON.
"""

from __future__ import annotations

import json
import sys

from ballastd.bench.measure import BenchJob, run_bench
from ballastd.errors import BallastError


def main() -> None:
    job = BenchJob.model_validate_json(sys.stdin.buffer.read())
    try:
        result, _ = run_bench(job)
    except BallastError as exc:
        print(json.dumps({"error": {"code": exc.code, "message": str(exc)}}))
        raise SystemExit(1) from exc
    print(result.model_dump_json())


if __name__ == "__main__":
    main()
