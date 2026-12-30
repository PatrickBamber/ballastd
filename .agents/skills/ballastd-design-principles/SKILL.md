---
name: ballastd-design-principles
description: "Durable principles for decisions about ballastd. Use before designing, changing or judging any ballastd feature, fix or benchmark."
---

# ballastd design principles

1. Small, well-typed core. Behaviour lives in types, schemas and tests, not prose (SCOPE.md).
2. Never admit work whose declared charge does not fit above the safety floor. Memory is credited back only after release is verified.
3. Fail closed: a corrupt state store, a memory figure the guard needs but cannot read, and unknown fields in config or requests all refuse.
4. Nothing leaves the host unasked: loopback by default and no telemetry sent anywhere. Beyond loopback the API needs bearer tokens; the optional link listener uses mutual TLS instead, and hears a client without a certificate only while an invitation or approved introduction is open.
5. Drivers launch argv only, never a shell. Tests must not touch host services (AGENTS.md).
6. One daemon per machine. Linked machines recommend; the user confirms, and the daemon there admits.
7. Measure honestly: a benchmark rule is committed before its suite runs, and raw data stays out of the repo.

Code-level invariants stay in AGENTS.md, which names the enforcing symbol for many of them.
