---
name: ballastd-design-principles
description: "Durable principles for decisions about ballastd. Use before designing, changing or judging any ballastd feature, fix or benchmark."
---

# ballastd design principles

1. Small, well-typed core. Behaviour lives in types, schemas and tests, not prose (SCOPE.md).
2. Never admit work that does not fit above the safety floor. Memory is credited back only after release is verified.
3. Fail closed: unreadable or corrupt state, unknown fields and missing tokens all refuse.
4. Nothing leaves the host unasked: loopback by default, bearer tokens beyond it, no telemetry sent anywhere.
5. Drivers launch argv only, never a shell. Tests never touch host services.
6. One daemon per machine. Linked machines recommend; the user confirms.
7. Measure honestly: benchmark rules are committed before the run and raw data stays out of the repo.

Code-level invariants stay in AGENTS.md, where they name the symbols that enforce them.
