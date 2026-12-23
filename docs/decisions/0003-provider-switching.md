# 0003: Switching a model between Ollama and vLLM

Status: proposed for 0.5. Nothing of this exists yet.

## Question

Somebody who serves a model with Ollama wants to serve it with vLLM instead, or back, from
the dashboard. What would ballastd have to know and do?

## What already works

Each provider can be a workload today, with its own command, memory, readiness probe and
metrics. A switch is then: stop one, start the other. Two things are missing: that both serve
the same purpose, and that the change is one step that can be undone.

## Proposal

An optional group of alternatives:

```toml
[[workloads]]
name = "chat-vllm"
provides = "chat"

[[workloads]]
name = "chat-ollama"
provides = "chat"
```

- `POST /switch {"provides": "chat", "to": "chat-ollama", "owner": …}` plans, stops the running
  alternative, waits for its verified release and starts the other one. It uses the planner,
  the locks and `approved_victims` as they are.
- If the new one does not become ready, the old one is started again. The answer says which
  one runs.
- At most one alternative runs, unless both fit and the request asks to keep the old one
  until the new one is ready.
- The dashboard shows a group as one card with a selector, and confirms as it does for an
  eviction.

## Open questions

- **Address.** The two listen on different ports. Either clients follow (`GET /workloads` could
  give the address), or both are configured on one port and never overlap. ballastd should
  not become a proxy for model traffic.
- **Model names** differ (`qwen3:32b` and `Qwen/Qwen3-32B`), and so do quantisation and
  results. The dashboard should show that, not hide it.
- **Ollama loads models by itself** and keeps them for a time. Its memory has to be charged
  for the largest model it may load, or it has to be limited to one.
- **The lease.** Does the holder of the old lease get the new one? Proposed: yes, for a switch
  by the holder; an operator's switch ends the lease as an eviction does.

## Not planned

Downloading models, converting them, or choosing a provider automatically.
