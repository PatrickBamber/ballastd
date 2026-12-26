# 2026-12-26-spark-shadow-24h

What would Auto Optimise have stopped in a day of real use? A DGX Spark was watched for a little over 24 hours
with the read token only. Shadow mode then decided on that record afterwards, on another computer. Nothing
was stopped.

## What was found

| Settings | Stops | When (UTC) | Workload | Room, limit | Available | Used again in 5, 15, 60 min |
| --- | --- | --- | --- | --- | --- | --- |
| Balanced, which is also the defaults | 1 | 26 December, 15:45:01 | `vllm-qwen4`, idle for 437.0 min | 8.26 GiB, 12.16 GiB | 20.06 GiB | no, no, no |
| Aggressive | 1 | 26 December, 15:44:16 | `vllm-qwen4`, idle for 436.3 min | 11.92 GiB, 24.33 GiB | 20.3 GiB | no, no, no |
| Tuned (below 3%, the *Careful* of the dashboard) and *careful* of the benchmark (below 0.5%) | 0 | | | | | |
| Each of these with 1, 2 or 4 h of protection after use | as without it | | | | | |

- The model was used last at about 08:28 and was idle from 08:42:59. By the record, memory was plentiful until 15:43, then other
  programs took about 36 GiB within a minute. It stayed short, but for about two minutes around 16:44. Both stops answer that,
  and would have given back 41.55 GiB.
- The model was not used again in the two hours that the record still covers, so neither stop was wrongful by the
  rule of 60 minutes.
- The tuned and careful settings never acted: room never fell below 5.1 GiB, or 4.2% of the memory. The safety floor was not touched.
- Replayed with `--hours 24`, the record gives the same stops and the same answers.

## What this can't show

- **How often a stop is wrongful.** Memory was short in one stretch of two hours only, with one model that could be stopped. One
  stop per arm is no rate, and "0 a day" in the table below is not a proof.
- **Whether protection after use helps.** The model had been idle for over seven hours, longer than any protection tried. Only the
  made-up arm *always-low*, which acts as if memory were always short, shows an effect: 2 of 5 stops were needed again within an
  hour, and 0 of 1 with 4 hours of protection.
- **Anything about the speech services.** `qwen3-tts` and `stt` report no figures of their use. It is unknown in every
  sample, so Auto Optimise never stops them, whatever its settings.
- **Which settings were in force on that machine.** The record does not hold them. "Balanced" and "Aggressive" are the defaults.
- **What took the memory.** It was none of the three workloads, whose usage stayed the same. The record has no reservations. It only shows
  that ballastd held back up to 5.96 GiB for charges and reservations at some time.
- **Other rules for idle.** Whether a model was idle comes from the daemon, with its own limit of 15 minutes. Another limit can't be replayed.
- What people would have done with the memory, and the seconds between two samples.

The arms with protection for Balanced and Aggressive were added after the record was seen. No rule is scored on this run. The
recording goes on to 72 hours.

<!-- results: written by `python -m benchmark report`, do not edit -->

SHA-256 of the private raw data: `ba85da7f6087601c3a975de0e5090c573c07093d4f0a612dd8218f3df18c1005`

## Figures

### shadow

- `failed_samples`: 0
- `hours`: 24.4
- `hours_limit`: None
- `samples`: 17574

|  | end | longest_gap_s | start |
| --- | --- | --- | --- |
| record | 2026-12-26T17:46:32+00:00 | 5.8 | 2026-12-25T17:22:00+00:00 |

|  | highest | lowest | median |
| --- | --- | --- | --- |
| room_pct | 44.0 | 4.2 | 42.3 |

### shadow: arms

|  | missed_per_day | needed_in_15_min | needed_in_5_min | needed_in_60_min | not_judged_in_60_min | stops | waited_s_per_day | without_room_s |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| aggressive | 0.0 | 0 | 0 | 0 | 0 | 1 | 0 | 0 |
| aggressive, protect 1 h | 0.0 | 0 | 0 | 0 | 0 | 1 | 0 | 0 |
| aggressive, protect 2 h | 0.0 | 0 | 0 | 0 | 0 | 1 | 0 | 0 |
| aggressive, protect 4 h | 0.0 | 0 | 0 | 0 | 0 | 1 | 0 | 0 |
| always-low | 1.97 | 0 | 0 | 2 | 0 | 5 | 379 | 0 |
| always-low, protect 1 h | 0.98 | 0 | 0 | 1 | 0 | 3 | 190 | 0 |
| always-low, protect 2 h | 0.98 | 0 | 0 | 1 | 0 | 2 | 95 | 0 |
| always-low, protect 4 h | 0.0 | 0 | 0 | 0 | 0 | 1 | 0 | 0 |
| balanced | 0.0 | 0 | 0 | 0 | 0 | 1 | 0 | 0 |
| balanced, protect 1 h | 0.0 | 0 | 0 | 0 | 0 | 1 | 0 | 0 |
| balanced, protect 2 h | 0.0 | 0 | 0 | 0 | 0 | 1 | 0 | 0 |
| balanced, protect 4 h | 0.0 | 0 | 0 | 0 | 0 | 1 | 0 | 0 |
| careful | 0.0 | 0 | 0 | 0 | 0 | 0 | 0 | 0 |
| careful, protect 1 h | 0.0 | 0 | 0 | 0 | 0 | 0 | 0 | 0 |
| careful, protect 2 h | 0.0 | 0 | 0 | 0 | 0 | 0 | 0 | 0 |
| careful, protect 4 h | 0.0 | 0 | 0 | 0 | 0 | 0 | 0 | 0 |
| tuned | 0.0 | 0 | 0 | 0 | 0 | 0 | 0 | 0 |
| tuned, protect 1 h | 0.0 | 0 | 0 | 0 | 0 | 0 | 0 | 0 |
| tuned, protect 2 h | 0.0 | 0 | 0 | 0 | 0 | 0 | 0 | 0 |
| tuned, protect 4 h | 0.0 | 0 | 0 | 0 | 0 | 0 | 0 | 0 |

### shadow: below_limit

|  | longest_s | total_s |
| --- | --- | --- |
| unified, below 0.5 % | 0 | 0 |
| unified, below 10 % | 3585 | 7161 |
| unified, below 20 % | 3635 | 7226 |
| unified, below 3 % | 0 | 0 |
| unified, below 50 % | 87872 | 87872 |

### shadow: pauses

|  | longest_min | over_15_min | over_1_h | over_1_min | over_4_h |
| --- | --- | --- | --- | --- | --- |
| vllm-qwen4 | 136 | 4 | 2 | 5 | 0 |

### shadow: pools

|  | available_max_gib | available_median_gib | available_min_gib | capacity_gib | floor_gib | held_back_max_gib | room_min_gib |
| --- | --- | --- | --- | --- | --- | --- | --- |
| unified | 65.34 | 59.07 | 16.9 | 121.63 | 6.08 | 5.96 | 5.1 |

### shadow: use

|  | changes | idle_pct | in_use_pct | reclaimable_pct | unknown_pct | usage_max_gib | usage_min_gib |
| --- | --- | --- | --- | --- | --- | --- | --- |
| qwen3-tts | 0 | 0.0 | 0.0 | 0.0 | 100.0 | 11.21 | 11.19 |
| stt | 0 | 0.0 | 0.0 | 0.0 | 100.0 | 6.64 | 6.59 |
| vllm-qwen4 | 9 | 55.4 | 44.6 | 55.4 | 0.0 | 41.58 | 41.35 |

### shadow: stops of aggressive; aggressive, protect 1 h; aggressive, protect 2 h; aggressive, protect 4 h

| Time (UTC) | Workload | Pool | Room GiB | Recorded room GiB | Available GiB | Wanted GiB | Frees GiB | Low for s | Idle min | Used again after min | In 5 min | In 15 min | In 60 min | Watched after min |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| 2026-12-26T15:44:16+00:00 | vllm-qwen4 | unified | 11.92 | 11.92 | 20.3 | 24.33 | 41.55 | 15 | 436.3 | - | no | no | no | 122.3 |

### shadow: stops of always-low

| Time (UTC) | Workload | Pool | Room GiB | Recorded room GiB | Available GiB | Wanted GiB | Frees GiB | Low for s | Idle min | Used again after min | In 5 min | In 15 min | In 60 min | Watched after min |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| 2026-12-26T01:11:53+00:00 | vllm-qwen4 | unified | 51.27 | 51.27 | 58.95 | 60.81 | 41.57 | 28193 | 15.0 | 121.4 | no | no | no | 994.7 |
| 2026-12-26T03:28:18+00:00 | vllm-qwen4 | unified | 51.43 | 51.43 | 59.11 | 60.81 | 41.57 | 800 | 15.0 | 86.8 | no | no | no | 858.2 |
| 2026-12-26T06:05:54+00:00 | vllm-qwen4 | unified | 52.62 | 52.62 | 60.58 | 60.81 | 41.57 | 4145 | 15.0 | 34.8 | no | no | yes | 700.6 |
| 2026-12-26T07:32:59+00:00 | vllm-qwen4 | unified | 51.96 | 51.96 | 59.92 | 60.81 | 41.56 | 3035 | 15.1 | 24.5 | no | no | yes | 613.5 |
| 2026-12-26T08:42:59+00:00 | vllm-qwen4 | unified | 52.36 | 52.36 | 60.32 | 60.81 | 41.56 | 2630 | 15.0 | - | no | no | no | 543.5 |

### shadow: stops of always-low, protect 1 h

| Time (UTC) | Workload | Pool | Room GiB | Recorded room GiB | Available GiB | Wanted GiB | Frees GiB | Low for s | Idle min | Used again after min | In 5 min | In 15 min | In 60 min | Watched after min |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| 2026-12-26T01:56:53+00:00 | vllm-qwen4 | unified | 51.14 | 51.14 | 58.82 | 60.81 | 41.57 | 30893 | 60.0 | 76.4 | no | no | no | 949.6 |
| 2026-12-26T04:13:18+00:00 | vllm-qwen4 | unified | 52.55 | 52.55 | 60.51 | 60.81 | 41.56 | 3500 | 60.0 | 41.8 | no | no | yes | 813.2 |
| 2026-12-26T09:27:59+00:00 | vllm-qwen4 | unified | 52.53 | 52.53 | 60.49 | 60.81 | 41.56 | 16271 | 60.0 | - | no | no | no | 498.5 |

### shadow: stops of always-low, protect 2 h

| Time (UTC) | Workload | Pool | Room GiB | Recorded room GiB | Available GiB | Wanted GiB | Frees GiB | Low for s | Idle min | Used again after min | In 5 min | In 15 min | In 60 min | Watched after min |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| 2026-12-26T02:56:53+00:00 | vllm-qwen4 | unified | 51.58 | 51.58 | 59.26 | 60.81 | 41.57 | 34493 | 120.0 | 16.4 | no | no | yes | 889.6 |
| 2026-12-26T10:28:00+00:00 | vllm-qwen4 | unified | 50.84 | 50.84 | 58.8 | 60.81 | 41.56 | 25982 | 120.0 | - | no | no | no | 438.5 |

### shadow: stops of always-low, protect 4 h

| Time (UTC) | Workload | Pool | Room GiB | Recorded room GiB | Available GiB | Wanted GiB | Frees GiB | Low for s | Idle min | Used again after min | In 5 min | In 15 min | In 60 min | Watched after min |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| 2026-12-26T12:28:00+00:00 | vllm-qwen4 | unified | 52.26 | 52.26 | 60.22 | 60.81 | 41.56 | 68760 | 240.0 | - | no | no | no | 318.5 |

### shadow: stops of balanced; balanced, protect 1 h; balanced, protect 2 h; balanced, protect 4 h

| Time (UTC) | Workload | Pool | Room GiB | Recorded room GiB | Available GiB | Wanted GiB | Frees GiB | Low for s | Idle min | Used again after min | In 5 min | In 15 min | In 60 min | Watched after min |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| 2026-12-26T15:45:01+00:00 | vllm-qwen4 | unified | 8.26 | 8.26 | 20.06 | 12.16 | 41.55 | 45 | 437.0 | - | no | no | no | 121.5 |

No stops: careful; careful, protect 1 h; careful, protect 2 h; careful, protect 4 h; tuned; tuned, protect 1 h; tuned, protect 2 h; tuned, protect 4 h.

<!-- end of results -->
