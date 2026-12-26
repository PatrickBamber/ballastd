# 2026-12-25-wrongful-stops

Which settings of Auto Optimise stop the fewest models that somebody wants back soon? A simulated
machine of 120 GiB, not a real one. A wrongful stop is a stop of a model that is asked for again
within an hour. 180 settings were tried on tuning days; the choice was then scored on 300 other days.

## What was found

- Acting later is what helps. Balanced as it is makes 2.7 wrongful stops a day. The settings tuned
  before (below 3% free, called `first` here) make 1.27, and acting only below 0.5% makes 0.7.
- People also wait less with later stops: 538 s a day instead of 671 s.
- Protecting models that were used in the last hours makes fewer wrongful stops too, but it leaves
  nothing to stop when memory really runs out: 0.253 kills for lack of memory a day instead of 0.05.
  So it is a setting, and it stays off by default.

## What failed

- U3: the careful settings had one kill more than Balanced in 300 days. That is too few to tell the
  two apart, but the rule asked for none, so it failed.

## What this can't show

- The use of the models is made up. Real use is recorded separately and gets a report of its own.
- The limit counts from above the safety floor, so at 0.5% the whole floor of real memory is still
  left. But then almost no new work is admitted, and the simulator knows only the spikes it was given.

<!-- results: written by `python -m benchmark report`, do not edit -->

SHA-256 of the private raw data: `dd8ccc5ad6b5b2b5db0fa1a482c8ae5ac82da85042fb587d5ac5e962cfb58613`

## Rules

| Rule | Claim | Limit | Measured | Verdict |
| --- | --- | --- | --- | --- |
| U1 | Careful settings make at most half as many wrongful stops as Balanced (needed again within an hour) | <= 0.5 | 0.26 | pass |
| U2 | They do not cost more waiting and kills than Balanced: the 95% interval of the ratio stays at or below 1 | <= 1.0 | 0.835 | pass |
| U3 | They do not run out of memory more often than Balanced | <= 0 | 0.003 | FAIL |

Not measured in this run: K1, K2, K3, A1, A2, O1, O2, P1, P2, P3, L1, L2, L3, L4, L5, R1, R2, S1, S2, S3, S4, S5, M1, M2, M3, G1, G2, G3, G4, G5, W1, W2, W3, T1, T2, T3, T4, T5, T6, T7, T8, T9, T10, T11, V1, V2, V3, V4, V5, V6, V7, N1, N2, N3, N4, N5, N6, N7.

## Figures

### protect

- `days_per_policy`: 300

|  | missed_ratio | cost_ratio | cost_high | ooms_more_per_day |
| --- | --- | --- | --- | --- |
| careful | 0.26 | 0.813 | 0.835 | 0.003 |

### protect: careful_settings

|  | balanced_pressure_s | balanced_room_percent | cooldown_s | protect_recent_s |
| --- | --- | --- | --- | --- |
| careful | 15.0 | 0.5 | 30.0 | 0.0 |

### protect: policies

|  | stops_per_day | missed_within_5_min | missed_within_15_min | missed_within_60_min | waited_s_per_day | evictions_per_day | ooms_per_day | room_mean_gib |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| off | 0.0 | 0.0 | 0.0 | 0.0 | 524 | 4.73 | 0.643 | 37.8 |
| balanced | 5.2 | 0.39 | 1.02 | 2.7 | 671 | 3.06 | 0.05 | 44.0 |
| aggressive | 9.34 | 0.87 | 2.13 | 5.19 | 894 | 1.99 | 0.05 | 50.6 |
| first | 2.38 | 0.2 | 0.48 | 1.27 | 570 | 4.15 | 0.05 | 40.0 |
| first-protected | 1.44 | 0.08 | 0.23 | 0.6 | 551 | 4.35 | 0.253 | 39.8 |
| balanced-protected | 3.01 | 0.2 | 0.48 | 1.19 | 606 | 3.74 | 0.253 | 43.3 |
| careful | 1.4 | 0.12 | 0.29 | 0.7 | 538 | 4.52 | 0.053 | 38.9 |

<!-- end of results -->
