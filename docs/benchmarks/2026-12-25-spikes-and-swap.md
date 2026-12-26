# Short spikes, swap, and vLLM's demand for free memory (0.6.0)

DGX Spark 128 GB, 25 December 2026, isolated daemon with small programs. Method:
[METHODOLOGY.md](METHODOLOGY.md).

## a. Short memory spikes

**ballastd's sampled peak misses most spikes shorter than its 2 s sweep.** It saw 2 of 10 host
spikes of 200 ms, 4 of 10 of 1 s and 10 of 10 of 3 s (M2 and M3 failed).

| Method | Host memory | CUDA memory | KV cache |
| --- | --- | --- | --- |
| Kernel's `memory.peak`, reset before | Every spike, also of 50 ms | **None**: CUDA memory is charged to no cgroup | None: the cache is allocated once |
| Reading every 20 ms | Every spike | Every spike | |
| vLLM's `/metrics` every 2 s | | | 40% |
| vLLM's `/metrics` every 250 ms | | | 94% |

`memory.peak` costs next to nothing, but also counts file cache, so it is an upper bound only.
The KV cache spikes came from one prompt of about 9,000 tokens and lasted 461 ms (median); a
reading of `/metrics` took 8.3 ms (p95).

**Recommendation: read faster while there is load.** Every 250 ms, but only NVML and `/metrics`,
and only while a server has running requests. It is the only method here that sees CUDA memory and
the KV cache, where the memory of a language model is. A full sweep that often would cost too
much. Even so a spike of 200 ms can fall between two readings, so the note in the reference stays
true.

## b. Swap instead of running out of memory

- **The gate holds.** A second program that does not fit was refused, also in 10 of 10 tries
  while the first one had not taken its memory yet.
- **G1 failed once in 10, and the gate was right.** The program before was slow to be released.
  The request waited until its memory was verified as free, and was then admitted correctly. The
  test had assumed that the memory was free already.
- **A wrong declaration gets in, and is named afterwards.** A program that took 1.01 GiB on a
  charge of 0.25 GiB was admitted. Optimise called it undersized, and the room for new work
  shrank.
- **Swap is invisible (G4 and G5 failed).** With half of a program swapped out, its shown usage
  fell from 777 to 384 MiB. Neither `GET /status` nor the dashboard named swap. The missing part
  was still held back, as the charge was large enough; with a charge that is too small it is not.
- **Memory pressure is half visible.** `ballast status` prints it. The dashboard mentions it only
  once it stops new starts.

So ballastd prevents the case if the charges are right, and does not detect it if they are wrong.
**Recommendation:** show swap in use, its rate and memory pressure in the pool's panel, and count
swapped memory in a workload's usage.

Not tested: two real large models at once, and whether the pressure guard trips then. That needs
the model in use to be stopped.

## c. Does ballastd warn as vLLM would?

**Yes, `plan` and the dashboard do.** For a command with `--gpu-memory-utilization` at 90% while
about half of the memory was free:

- `ballast plan` printed: "warning: vLLM is told to use 90% of the memory
  (--gpu-memory-utilization), so it may stop unless … is free at the start", with both sizes and
  the share that would fit.
- The dashboard stopped at a dialog before the start, "It may fail to start: …", with the same
  text.
- Neither warned when enough was free.

Three limits: it is a warning, never a refusal. `ballast lease acquire` starts the program
**without** the warning (W3 failed). And a command that does not name the option gets none,
although vLLM has a high default.

## Found on the way

- **Starts at the same moment fail.** Four small programs asked for together, with far more
  memory than they need: 28 of 80 starts failed with `probe_error`, in 19 of 20 rounds. A sweep
  that began before one program was launched has no reading of it, and that fails the other
  one's admission. Nothing unsafe happens, but the caller gets an error.
- **Some stops take long to verify.** Of 290 stops of tiny programs, trial runs included, 18 took
  over 2 s, 9 over 20 s, the longest 85.62 s; the median was 0.34 s. In each slow one that was
  looked at, one dirty 4 KiB file page was left, such as from a last line in a log. ballastd
  counts it as held until the kernel has written it. The charge is kept meanwhile, so this is
  safe, but an eviction waits.

Neither is fixed here.

<!-- results: written by `python -m benchmark report`, do not edit -->

SHA-256 of the private raw data: `70ed1d76fad0c50f00463ac7b5cd4c49efc44ea1046a9e661bc885684efa1378`

## Rules

| Rule | Claim | Limit | Measured | Verdict |
| --- | --- | --- | --- | --- |
| M1 | A host spike of 200 ms: a reset `memory.peak` sees it every time | >= 100 | 100 | pass |
| M2 | A host spike of 200 ms: ballastd's own sampled peak sees it at least 90% of the time | >= 90 | 20 | FAIL |
| M3 | A CUDA spike of 200 ms: ballastd's own sampled peak sees it at least 90% of the time | >= 90 | 10 | FAIL |
| G1 | A second model that does not fit is refused every time | >= 100 | 90 | FAIL |
| G2 | It is also refused while the first model has not taken its memory yet | >= 100 | 100 | pass |
| G3 | A program that takes four times its charge is named in the advice | >= 1 | 1 | pass |
| G4 | When part of a workload is swapped out, the usage shown still covers at least 90% of what it allocated | >= 90 | 49 | FAIL |
| G5 | `GET /status` says that swap is in use | >= 1 | 0 | FAIL |
| W1 | `ballast plan` warns if less memory will be free than `--gpu-memory-utilization` asks for | >= 1 | 1 | pass |
| W2 | It does not warn if enough will be free | <= 0 | 0 | pass |
| W3 | `ballast lease acquire` gives the same warning | >= 1 | 0 | FAIL |

Not measured in this run: K1, K2, K3, A1, A2, O1, O2, P1, P2, P3, L1, L2, L3, L4, L5, R1, R2, S1, S2, S3, S4, S5, T1, T2, T3, T4, T5, T6, T7, T8, T9, T10, T11, U1, U2, U3, V1, V2, V3, V4, V5, V6, V7, N1, N2, N3, N4, N5, N6, N7.

## Figures

### spikes: host

|  | n | sweep_caught_pct | kernel_caught_pct | trace_caught_pct | kernel_read_us_p95 |
| --- | --- | --- | --- | --- | --- |
| 50 | 10 | 0 | 100 | 100 | 76.8 |
| 200 | 10 | 20 | 100 | 100 | 35.7 |
| 1000 | 10 | 40 | 100 | 100 | 28.4 |
| 3000 | 10 | 100 | 100 | 100 | 53.9 |

### spikes: cuda

|  | n | sweep_caught_pct | kernel_caught_pct | trace_caught_pct | kernel_read_us_p95 |
| --- | --- | --- | --- | --- | --- |
| 200 | 10 | 10 | 0 | 100 | 36.8 |
| 1000 | 10 | 60 | 0 | 100 | 64.3 |

### kv_spikes

- `rounds`: 5
- `peak_share_median`: 0.2917
- `spike_ms_median`: 461
- `read_ms_p95`: 8.3

### kv_spikes: caught_pct

|  | caught_pct |
| --- | --- |
| every 100 ms | 100 |
| every 250 ms | 94 |
| every 500 ms | 85 |
| every 1000 ms | 63 |
| every 2000 ms | 40 |
| every 5000 ms | 16 |

### together

- `rounds`: 20
- `starts`: 80
- `failed`: 28
- `rounds_with_a_failure`: 19
- `answers`: probe_error, started

### stops

- `over_2_s`: 18
- `over_20_s`: 9

|  | n | p50 | p95 | max |
| --- | --- | --- | --- | --- |
| seconds | 290 | 0.34 | 4.13 | 85.62 |

### dashboard

|  | dialog_shown | dialog_warns | swap_or_pressure_named |
| --- | --- | --- | --- |
| too-much | 1 | 1 | 0 |
| enough | 0 | 0 | 0 |

### gate

|  | n | as_expected_pct | answers |
| --- | --- | --- | --- |
| does-not-fit | 10 | 90 | admitted, insufficient_memory |
| first-still-loads | 10 | 100 | refused |

### warning

|  | plan_exit | plan_warns | acquire_exit | acquire_warns |
| --- | --- | --- | --- | --- |
| too-much | 0 | 1 | 0 | 0 |
| enough | 0 | 0 | 0 | 0 |
| no-flag | 0 | 0 | 0 | 0 |

### undeclared

- `charge_gib`: 0.25
- `usage_gib`: 1.01
- `room_lost_gib`: 0.85
- `state`: running
- `advice`: cache undersized
- `noticed`: 1

### swap

- `usage_before_mib`: 777
- `usage_after_mib`: 384
- `swapped_mib`: 775
- `usage_covers_swapped_pct`: 49
- `debt_after_mib`: 640
- `scope_stalled_ms`: 271
- `scope_some_avg10_max`: 1.22
- `host_some_avg10_max`: 0.0
- `thrashing_reported`: 0
- `swap_shown`: 0

<!-- end of results -->
