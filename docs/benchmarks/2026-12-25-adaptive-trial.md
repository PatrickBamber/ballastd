# Should Auto Optimise adapt itself? (simulated, first run)

**A review found faults in this run. [The second run](2026-12-25-adaptive-trial-2.md) corrects them, on new days and with the
adaptive arms also starting from the tuned settings.** The figures below stay as they were scored:

- The learner started from the figures of Aggressive, the worst fixed arm, and the controller from Balanced. So part of the
  learner's cost is not its own.
- Every use waited up to 4 s for the next step of the simulation, in all arms alike. That moves all ratios towards 1.
- The time a stop takes was left out, and what was loaded again was still taken for recently used.

25 December 2026, on the branch for the settings under Advanced. The question, the arms and the reasons:
[decision 0012](../decisions/0012-adaptive-auto-optimise.md). How it is done:
[METHODOLOGY.md](METHODOLOGY.md#the-adaptive-trial). The rules were committed before this run.

## Result

**No. Well chosen fixed settings beat everything that adapts itself, so no adaptive mode is built.**

- **The feedback controller** cost 1.097 times as much as the tuned fixed settings, where the rule asked for nine tenths at most. It was a little better
  than Balanced as it is now, 877 against 903 s of cost per day, which is far from the margin it needed.
- **The learner** cost 1.228 times as much. It stops more often than the tuned settings, 6.3 against
  2.3 times a day.
- **The local language model** gave five valid proposals. All five were worse than the present defaults on the days that check
  them, by 4 to 31%, so none was adopted. The check did its work. Its arm therefore shows the defaults.
- **Memory** ran out about as often with every arm but `off`: 0.06 to 0.08 times a day, against 0.67 without Auto Optimise. The
  rules T7 to T9 failed by four, two and two kills in 300 days, which is too few to tell the arms apart.
- **Overhead** decided nothing: about 10 µs per decision and 1 KiB.

## What it suggests about the defaults

The tuned settings wait until much less is free (3% instead of 10%) and then act sooner (15 s instead of 45 s). They stopped
less than half as often as Balanced, 2.3 against 5.2 times a day, and cost 12% less. That is a hint, not a proof, as the days are
made up. The defaults stay until it is measured on a real machine. To try it now, on a machine with one large pool:
`ballast auto set balanced_room_percent=3 balanced_pressure_s=15 cooldown_s=30`.

## What this can't show

- The days and the machine are simulated. A test shows that the simulated trigger, pause and choice
  give the same stops as the real ones. Nothing shows that the days are like yours.
- The tuned settings were chosen on days of the same five kinds. A machine whose use is of another kind would lose some of that
  advantage, and there the controller may do better.
- One controller and one learner were tried, with constants chosen by hand. Better ones may exist.
- The model answered five times to one summary, with thinking switched off. Another prompt or model may do better.
- 600 s for a kill is a judgement. Counted as 0 s, `off` is the best arm. In all four cases a fixed arm wins.

<!-- results: written by `python -m benchmark report`, do not edit -->

SHA-256 of the private raw data: `33672ec5bd788ff1b7f7c25075a6eaabe74efd069266a456bc78ddb145888418`

## Rules

| Rule | Claim | Limit | Measured | Verdict |
| --- | --- | --- | --- | --- |
| T1 | The feedback controller costs at least 10% less than the best fixed arm | <= 0.9 | 1.097 | FAIL |
| T2 | The 95% interval of that ratio stays at or below 1 | <= 1.0 | 1.113 | FAIL |
| T3 | The online learner costs at least 10% less than the better of the controller and the best fixed arm | <= 0.9 | 1.228 | FAIL |
| T4 | The 95% interval of that ratio stays at or below 1 | <= 1.0 | 1.254 | FAIL |
| T5 | Settings proposed by the local model cost at least 10% less than the best fixed arm | <= 0.9 | 1.13 | FAIL |
| T6 | The 95% interval of that ratio stays at or below 1 | <= 1.0 | 1.151 | FAIL |
| T7 | The controller: no more kills for lack of memory than the arm it is compared with | <= 0 | 0.013 | FAIL |
| T8 | The learner: no more kills for lack of memory than the arm it is compared with | <= 0 | 0.007 | FAIL |
| T9 | The advisor's settings: no more kills for lack of memory than the arm it is compared with | <= 0 | 0.007 | FAIL |
| T10 | The learner decides within 1 ms, as the highest mean of any run | <= 1000 | 12.6 | pass |
| T11 | The learner keeps at most 16 KiB | <= 16384 | 1093 | pass |

Not measured in this run: K1, K2, K3, A1, A2, O1, O2, P1, P2, P3, L1, L2, L3, L4, L5, R1, R2, S1, S2, S3, S4, S5, M1, M2, M3, G1, G2, G3, G4, G5, W1, W2, W3, U1, U2, U3, V1, V2, V3, V4, V5, V6, V7, N1, N2, N3, N4, N5, N6, N7.

## Figures

### adaptive

- `best_fixed`: tuned
- `days_per_policy`: 300

|  | against | ratio | low | high | ooms_more_per_day | decision_us_max | state_bytes_max | ratio_if_oom_0_s | ratio_if_oom_1800_s | ratio_if_oom_3600_s |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| advisor | tuned | 1.13 | 1.11 | 1.151 | 0.007 | 10.5 | 2 | 1.181 | 1.128 | 1.126 |
| controller | tuned | 1.097 | 1.083 | 1.113 | 0.013 | 11.7 | 18 | 1.139 | 1.107 | 1.119 |
| learner | tuned | 1.228 | 1.202 | 1.254 | 0.007 | 12.6 | 1093 | 1.288 | 1.217 | 1.205 |

|  | balanced | proposal-0 | proposal-1 | proposal-2 | proposal-3 | proposal-4 | tuned |
| --- | --- | --- | --- | --- | --- | --- | --- |
| check_cost_s_per_day | 834 | 1017 | 990 | 867 | 1096 | 928 | 747 |

### adaptive: policies

|  | cost_s_per_day | cost_sd_of_seeds | waited_s_per_day | mean_of_p95_waits_s | evictions_per_day | stops_per_day | regretted_per_day | ooms_per_day | room_mean_gib | below_floor_pct |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| off | 1133 | 169 | 729 | 71 | 4.96 | 0.0 | 0.0 | 0.673 | 38.1 | 1.39 |
| balanced | 903 | 101 | 861 | 76 | 3.21 | 5.18 | 1.93 | 0.07 | 44.0 | 0.07 |
| aggressive | 1108 | 103 | 1070 | 87 | 2.28 | 9.1 | 3.57 | 0.063 | 50.2 | 0.07 |
| controller | 877 | 101 | 831 | 75 | 3.53 | 4.37 | 1.56 | 0.077 | 43.1 | 0.07 |
| learner | 981 | 95 | 939 | 79 | 2.9 | 6.32 | 2.08 | 0.07 | 48.3 | 0.07 |
| tuned | 799 | 87 | 761 | 70 | 4.31 | 2.32 | 0.79 | 0.063 | 40.5 | 0.07 |
| advisor | 903 | 101 | 861 | 76 | 3.21 | 5.18 | 1.93 | 0.07 | 44.0 | 0.07 |

### adaptive: by_scenario

|  | agents | rotation | batch | growth | shift |
| --- | --- | --- | --- | --- | --- |
| off | 973 | 745 | 341 | 2209 | 1398 |
| balanced | 1148 | 737 | 427 | 1153 | 1051 |
| aggressive | 1378 | 848 | 560 | 1493 | 1261 |
| controller | 1096 | 738 | 411 | 1109 | 1030 |
| learner | 1213 | 813 | 446 | 1289 | 1145 |
| tuned | 1002 | 653 | 363 | 1030 | 946 |
| advisor | 1148 | 737 | 427 | 1153 | 1051 |

### adaptive: settings

- `advisor`: none adopted

|  | balanced_pressure_s | balanced_room_percent | cooldown_s | stops_per_pass |
| --- | --- | --- | --- | --- |
| tuned | 15.0 | 3.0 | 30.0 | 1 |

<!-- end of results -->
