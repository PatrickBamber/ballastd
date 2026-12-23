# 0002: The dashboard has no front-end libraries and shows only real figures

Status: accepted, December 2026.

## Question

The dashboard (`/ui`) gets cards, a graph and live figures. What does it need for that, and
where do the figures come from?

## Decision

**No new dependency**, neither in the page nor in the daemon.

| Need | Used | Instead of |
| --- | --- | --- |
| Graph | SVG from about 200 lines of JavaScript, fixed in three columns: holders, workloads, pools | A graph library, which needs a build step or a copy in the repository |
| Sparklines and rings | SVG paths; the history is only what this page has seen | A chart library |
| Animation | CSS, off with `prefers-reduced-motion` | An animation library |
| vLLM | `GET /metrics`, five known series read with one pattern | `prometheus-client`, which is made for the serving side |
| Ollama | `GET /api/ps` | The `ollama` package |
| CPU and network of the host | `/proc/stat`, `/proc/net/dev` | `psutil`, a compiled package for two figures |

**Figures are real or absent.** A model server is asked only if its workload has
`[workloads.metrics]`, and only while it runs. The address has to be on a loopback host, as
with readiness probes: no redirects or proxies, no credentials unless `api_key_env` is set, 1.5 seconds and 4 MiB at most. What it
does not report is left out. A rate needs two samples, so it is missing in the first
seconds, after a long pause and after the server restarted, and never shown as 0. `ballast demo`
shows none, as nothing real runs there.

**`GET /activity` takes a sample when somebody looks**, at most every 2 seconds, however many
look. No admission decision uses it. Since `ballast optimise` ([0004](0004-optimise.md)) the daemon
also reads each configured server in the background, at least every 15 seconds, as only that shows how
long nobody used it. Those readings decide nothing but what `optimise` may offer.

## The drawer with details

`GET /workloads/{id}` gives what the daemon saw of one workload (`history.py`): a sample of its memory
every 5 seconds and a token rate per reading, 360 of each at most; the highest memory of every sweep; the
last 32 events. It is a ring buffer in memory: no table, no dependency, and it starts again with the
daemon, which the drawer says. The peak it shows is therefore no basis for sizing `charges`; that
needs the store ([0004](0004-optimise.md), proposed for 0.5).

Each kind of model server is one entry in `metrics._PROVIDERS`: a path and a function from its answer to
a typed reading. A workload without one has no section in the drawer, not an empty one.

`argv` can hold a secret although it should not. `masking.py` hides what looks like one in every answer
that has a command. It is a safety net that knows names such as `--api-key` or `HF_TOKEN=`, no proof.

## Limits

- vLLM's own `--api-key` leaves `/metrics` open, but a proxy or middleware in front may not. For that,
  `api_key_env` names a variable of the daemon's environment. The key goes to the configured loopback
  address only and is never logged or shown. A workload gets it only if its own `docker_args` ask for that
  variable (`-e NAME`). Without a usable key nothing is asked.
  ballastd's own tokens cannot be named. launchd has no file for such a variable
  (`serve --env-file` accepts only ballastd's tokens), so there it has to be set another way.
- CPU and network only on Linux. macOS and Windows would need more native code or `psutil`;
  the dashboard leaves them out there.
- Ollama does not report tokens per second or waiting requests, so only the loaded models
  and their sizes are shown.
- `depends_on` is only information: a graph and a warning. Nothing is started, stopped or
  kept because of it.
