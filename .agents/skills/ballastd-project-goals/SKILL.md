---
name: ballastd-project-goals
description: "How success is measured for ballastd and each subsystem, and which command measures it."
---

# ballastd project goals

Overall: one daemon per machine that admits, leases and releases memory-heavy local AI workloads without pushing the host into swap or OOM, on Linux, macOS and Windows.

| Measure | How | Bar |
|---|---|---|
| Safety properties hold | pytest, Hypothesis, TLA+ ledger model (formal/) | all green, zero warnings (ruff, mypy) |
| No over-admission | formal model + scripts/guard_replay.py | 0 violations |
| Admission and status latency | scripts/benchmark/speed.py | no regression vs last release (target: Patrick to set) |
| Platforms | CI on Linux, macOS, Windows; live dogfood per OS | pass on every supported OS |
| Hygiene | scripts/check_hygiene.py, privacy-scan history | clean |
