"""``PYTHONPATH=scripts python -m benchmark SUITE --out DIRECTORY``"""

from __future__ import annotations

import argparse
from pathlib import Path

from benchmark import (
    adaptive,
    isolated,
    journal,
    live,
    pressure,
    protect,
    report,
    shadow_replay,
    speed,
    spikes,
    standin,
    trial,
)
from benchmark.common import outside

SUITES = [
    "live",
    "isolated",
    "journal",
    "speed",
    "spikes",
    "pressure",
    "adaptive",
    "protect",
    "shadow",
    "trial",
    "standin",
    "report",
]


def positive(text: str) -> float:
    found = float(text)
    if not found > 0:
        raise argparse.ArgumentTypeError("must be more than 0")
    return found


def main() -> None:
    parser = argparse.ArgumentParser(prog="benchmark", description=__doc__)
    parser.add_argument("suite", choices=SUITES)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--quick", action="store_true", help="a trial of the harness, not scored")
    parser.add_argument("--model", default="qwen4-35b-a3b", help="the served model name")
    parser.add_argument("--workload", default="vllm-qwen4", help="speed: its profile in ballastd")
    parser.add_argument(
        "--profile",
        action="append",
        help="journal: a profile to include, repeatable",
    )
    parser.add_argument(
        "--hours",
        type=positive,
        help="shadow: only the records of this many hours after the first one",
    )
    args = parser.parse_args()
    args.out = outside(args.out)
    if args.suite == "live":
        live.main(args.out, quick=args.quick)
    elif args.suite == "isolated":
        isolated.main(args.out, quick=args.quick)
    elif args.suite == "journal":
        journal.main(args.out, set(args.profile or ["vllm-qwen4", "qwen3-tts", "stt"]))
    elif args.suite == "speed":
        speed.main(args.out, args.model, args.workload, quick=args.quick)
    elif args.suite == "spikes":
        spikes.main(args.out, args.model, quick=args.quick)
    elif args.suite == "pressure":
        pressure.main(args.out, quick=args.quick)
    elif args.suite == "adaptive":
        adaptive.main(args.out, args.model, quick=args.quick)
    elif args.suite == "protect":
        protect.main(args.out, quick=args.quick)
    elif args.suite == "shadow":
        shadow_replay.main(args.out, args.hours)
    elif args.suite == "trial":
        trial.main(args.out, quick=args.quick)
    elif args.suite == "standin":
        standin.main(args.out, quick=args.quick)
    else:
        report.main(args.out)


if __name__ == "__main__":
    main()
