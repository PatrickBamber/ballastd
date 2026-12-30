---
name: ballastd-project-goals
description: "How success is measured for ballastd, and which command or CI job measures each part."
---

# ballastd project goals

Overall: one daemon per machine that admits, leases and releases memory-heavy local AI workloads, with the aim of keeping the host out of swap and OOM, on Linux, macOS (Apple Silicon) and Windows. It relies on declared charges, so a wrong declaration can still be admitted.

| Measure | How | Bar |
|---|---|---|
| Safety properties hold | pytest with Hypothesis tests; TLA+ model of the ledger (formal/, bounded, not the daemon code); ruff and mypy | all pass, zero warnings; strict expected failures stay expected |
| No over-admission | SafeDecision in the formal model and in tests/test_ledger_properties.py | 0 violations, except in the deliberately broken model configs, which must fail |
| Admission and status latency | ballast bench on both versions, compared by hand | no regression vs last release (target: Patrick to set) |
| Platforms | CI: full pytest on Linux and macOS, selected tests on Windows; live dogfood per OS | pass on every supported OS |
| Hygiene | scripts/check_hygiene.py (tracked files), also with --history (commits) | clean |
