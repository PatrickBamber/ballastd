---
name: ballastd-empirical-research
description: "Test a new ballastd ask or idea against ballastd-design-principles and ballastd-project-goals with evidence before building it."
---

# ballastd empirical research

1. Write the claim in one sentence, with the subsystem and the number that would show it worked. Fix the bar before running anything.
2. Check ballastd-design-principles. A hard conflict (admit below the floor, credit unverified release, fail open, expose the host, shell drivers) stops the idea unless Patrick decides otherwise.
3. Find the measure in ballastd-project-goals. If none exists, propose one and mark it TODO.
4. Get evidence, cheapest first: .venv/bin/pytest -q; python3 scripts/fuzz_harness.py for the touched target; the formal model for ledger changes; scripts/guard_replay.py for admission; ballast bench for admission and status latency; live dogfood on each supported OS for behaviour.
5. Compare before and after on the same commit base and machine. Keep every result, including failures.
6. Write the verdict with evidence paths.

Pass: principles hold, the measure meets the bar, ruff and mypy clean, no regression on other platforms, evidence is real output. Fail: any principle broken, worse measure, or missing evidence.

Skill edits: blinded A/B on the same real past tasks; adopt only if the result improves without breaking a principle.
