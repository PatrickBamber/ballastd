# Should Auto Optimise adapt itself? (simulated, second run)

25 December 2026, with the simulator corrected after a review of the [first run](2026-12-25-adaptive-trial.md), on new
days. The question, the arms and the reasons: [decision 0012](../decisions/0012-adaptive-auto-optimise.md). How it is done:
[METHODOLOGY.md](METHODOLOGY.md#the-adaptive-trial).

## Result

**No. No arm that adapts itself beats well chosen fixed settings, so no adaptive mode is built.** Costs are compared with the
tuned fixed settings:

- **The feedback controller** cost 1.114 times as much. Started from the tuned settings it cost 1.058 times as much: it moved away from
  good figures.
- **The learner** cost 1.286 times as much from the figures of Aggressive, and 1.102 times from those of Balanced. Started from the
  tuned settings it was level, at 1.002 times: choosing by what is likely to be missed gained nothing.
- **The local language model** gave five valid proposals. All were worse than the present defaults on the days that check them,
  so none was adopted, and its arm shows the defaults.
- **Against Balanced as it is now**, the controller (694) and the learner that starts there (686) were a little cheaper than its 722 s
  per day. Changing the fixed figures gained more: 623.
- **Memory** ran out about 0.05 times a day with every arm but `off`, which had 0.77. The differences behind T7 to T9 are two or three
  kills in 300 days, too few to tell the arms apart.
- **Overhead** decided nothing: some 10 to 25 µs per decision and 1 KiB.

## What it suggests about the defaults

The tuned settings are the same as in the first run: wait until much less is free (3% instead of 10%), then act sooner (15 s instead
of 45 s). They stopped less than half as often as Balanced, 2.35 against 5.07 times a day, and cost 14% less. That is a hint, not a proof,
as the days are made up. The defaults stay until it is measured on a real machine. To try it now:
`ballast auto set balanced_room_percent=3 balanced_pressure_s=15 cooldown_s=30`.

## What this can't show

- The days and the machine are simulated. A test shows that the simulated trigger, pause and choice give the same stops as
  the real ones. Nothing shows that the days are like yours.
- The tuned settings were chosen on other days of the same five kinds. On a machine whose use is of another kind they would lose
  some of that advantage, and there an adaptive arm may do better.
- Below 3% of free memory the learner no longer holds anything back, so started from the tuned settings it only chooses which one to stop.
- One controller and one learner were tried, with constants chosen by hand. Another prompt or model may advise better.
- The three arms that start elsewhere were added after the first result was known.
- 600 s for a kill is a judgement. Counted as 0 s, `off` is the best arm. In all four cases a fixed arm wins.

<!-- results: written by `python -m benchmark report`, do not edit -->

SHA-256 of the private raw data: `7e4a5e3fb727e976168ca8844791e4eb0d46a8cb1b6b3c19c8f6609bb15f3b08`

## Rules

| Rule | Claim | Limit | Measured | Verdict |
| --- | --- | --- | --- | --- |
| T1 | The feedback controller costs at least 10% less than the best fixed arm | <= 0.9 | 1.114 | FAIL |
| T2 | The 95% interval of that ratio stays at or below 1 | <= 1.0 | 1.139 | FAIL |
| T3 | The online learner costs at least 10% less than the better of the controller and the best fixed arm | <= 0.9 | 1.286 | FAIL |
| T4 | The 95% interval of that ratio stays at or below 1 | <= 1.0 | 1.32 | FAIL |
| T5 | Settings proposed by the local model cost at least 10% less than the best fixed arm | <= 0.9 | 1.16 | FAIL |
| T6 | The 95% interval of that ratio stays at or below 1 | <= 1.0 | 1.182 | FAIL |
| T7 | The controller: no more kills for lack of memory than the arm it is compared with | <= 0 | 0.01 | FAIL |
| T8 | The learner: no more kills for lack of memory than the arm it is compared with | <= 0 | 0.007 | FAIL |
| T9 | The advisor's settings: no more kills for lack of memory than the arm it is compared with | <= 0 | 0.007 | FAIL |
| T10 | The learner decides within 1 ms, as the highest mean of any run | <= 1000 | 8.2 | pass |
| T11 | The learner keeps at most 16 KiB | <= 16384 | 1098 | pass |

Not measured in this run: K1, K2, K3, A1, A2, O1, O2, P1, P2, P3, L1, L2, L3, L4, L5, R1, R2, S1, S2, S3, S4, S5, M1, M2, M3, G1, G2, G3, G4, G5, W1, W2, W3, U1, U2, U3, V1, V2, V3, V4, V5, V6, V7, N1, N2, N3, N4, N5, N6, N7.

## Figures

### adaptive

- `best_fixed`: tuned
- `days_per_policy`: 300

|  | against | ratio | low | high | ooms_more_per_day | decision_us_max | state_bytes_max | ratio_if_oom_0_s | ratio_if_oom_1800_s | ratio_if_oom_3600_s |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| advisor | tuned | 1.16 | 1.138 | 1.182 | 0.007 | 8.5 | 2 | 1.225 | 1.159 | 1.157 |
| controller | tuned | 1.114 | 1.094 | 1.139 | 0.01 | 17.6 | 17 | 1.171 | 1.122 | 1.133 |
| learner | tuned | 1.286 | 1.253 | 1.32 | 0.007 | 8.2 | 1098 | 1.364 | 1.274 | 1.259 |
| learner-balanced | tuned | 1.102 | 1.079 | 1.128 | 0.013 | 10.0 | 1098 | 1.155 | 1.117 | 1.136 |
| controller-tuned | tuned | 1.058 | 1.048 | 1.067 | 0.0 | 15.0 | 17 | 1.119 | 1.053 | 1.047 |
| learner-tuned | tuned | 1.002 | 0.998 | 1.008 | 0.0 | 25.4 | 1098 | 1.058 | 1.002 | 1.002 |

|  | balanced | proposal-0 | proposal-1 | proposal-2 | proposal-3 | proposal-4 | tuned |
| --- | --- | --- | --- | --- | --- | --- | --- |
| check_cost_s_per_day | 686 | 1024 | 875 | 745 | 878 | 779 | 599 |

### adaptive: policies

|  | cost_s_per_day | cost_sd_of_seeds | waited_s_per_day | mean_of_p95_waits_s | evictions_per_day | stops_per_day | regretted_per_day | ooms_per_day | room_mean_gib | below_floor_pct |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| off | 1027 | 166 | 563 | 68 | 4.72 | 0.0 | 0.0 | 0.773 | 38.3 | 1.31 |
| balanced | 722 | 121 | 690 | 74 | 3.02 | 5.07 | 1.77 | 0.053 | 44.2 | 0.06 |
| aggressive | 946 | 109 | 918 | 88 | 1.99 | 9.37 | 3.46 | 0.047 | 50.9 | 0.06 |
| controller | 694 | 121 | 660 | 72 | 3.3 | 4.4 | 1.54 | 0.057 | 43.3 | 0.07 |
| learner | 801 | 122 | 769 | 78 | 2.6 | 6.55 | 2.06 | 0.053 | 48.7 | 0.06 |
| learner-balanced | 686 | 112 | 650 | 70 | 3.32 | 3.9 | 1.23 | 0.06 | 43.7 | 0.06 |
| tuned | 623 | 121 | 595 | 67 | 4.1 | 2.35 | 0.77 | 0.047 | 40.9 | 0.06 |
| advisor | 722 | 121 | 690 | 74 | 3.02 | 5.07 | 1.77 | 0.053 | 44.2 | 0.06 |
| controller-tuned | 659 | 126 | 631 | 70 | 3.43 | 3.83 | 1.35 | 0.047 | 42.4 | 0.06 |
| learner-tuned | 624 | 121 | 596 | 67 | 4.1 | 2.31 | 0.76 | 0.047 | 40.9 | 0.06 |

### adaptive: by_scenario

|  | agents | rotation | batch | growth | shift |
| --- | --- | --- | --- | --- | --- |
| off | 796 | 484 | 298 | 2303 | 1256 |
| balanced | 922 | 426 | 376 | 1067 | 821 |
| aggressive | 1142 | 523 | 505 | 1438 | 1119 |
| controller | 861 | 457 | 364 | 988 | 799 |
| learner | 971 | 506 | 386 | 1205 | 935 |
| learner-balanced | 849 | 433 | 330 | 1040 | 781 |
| tuned | 763 | 388 | 313 | 911 | 739 |
| advisor | 922 | 426 | 376 | 1067 | 821 |
| controller-tuned | 841 | 426 | 335 | 915 | 775 |
| learner-tuned | 765 | 387 | 313 | 921 | 736 |

### adaptive: settings

- `advisor`: none adopted

|  | balanced_pressure_s | balanced_room_percent | cooldown_s | stops_per_pass |
| --- | --- | --- | --- | --- |
| tuned | 15.0 | 3.0 | 30.0 | 1 |

<!-- end of results -->
