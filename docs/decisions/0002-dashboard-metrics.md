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
with readiness probes: no credentials, redirects or proxies, 1.5 seconds and 4 MiB at most. What it
does not report is left out. A rate needs two samples, so it is missing in the first
seconds, after a long pause and after the server restarted, and never shown as 0. `ballast demo`
shows none, as nothing real runs there.

**`GET /activity` takes a sample when somebody looks**, at most every 2 seconds, however many
look. No admission decision uses it. Since `ballast optimise` ([0004](0004-optimise.md)) the daemon
also reads each configured server in the background, at least every 15 seconds, as only that shows how
long nobody used it. Those readings decide nothing but what `optimise` may offer.

## Limits

- ballastd sends no credentials, so a server that asks for a key on `/metrics` shows no figures.
  vLLM's own `--api-key` leaves `/metrics` open; a proxy or middleware in front may not.
- CPU and network only on Linux. macOS and Windows would need more native code or `psutil`;
  the dashboard leaves them out there.
- Ollama does not report tokens per second or waiting requests, so only the loaded models
  and their sizes are shown.
- `depends_on` is only information: a graph and a warning. Nothing is started, stopped or
  kept because of it.
