# 0012: Should Auto Optimise adapt itself?

Status: decided by a trial, December 2026: **no adaptive mode**. The rules below were committed before the scored run.

## Outcome

Nothing that adapts itself beat fixed settings that were tuned once. The controller cost 11% more and the learner 29% more. Started
from the tuned settings themselves, the controller cost 6% more and the learner the same. None of the five proposals of the
language model beat even the defaults ([second run](../benchmarks/2026-12-25-adaptive-trial-2.md); the
[first one](../benchmarks/2026-12-25-adaptive-trial.md) had faults that a review found, and the same outcome). By the rules nothing
further is built: no adaptive mode, no telemetry, no advisor. The settings under Advanced are the answer for whoever wants to tune.

Two things could reopen this: figures of real days that contradict the simulated ones, or a controller that beats tuned settings
by these rules. The harness stays for that. Whether the defaults should move towards the tuned settings is a separate question, to be
answered on a real machine.

## Question

Auto Optimise stops an idle workload if memory stays low ([0004](0004-optimise.md)). When it acts is
set by fixed figures, which users can change under Advanced. Would it do better if it changed them itself,
from what happens on the machine? And how much machinery does that need?

## What others found

Figures are those the authors report.

- **Learning when something is used again works for cloud functions.** A histogram of the pauses of each
  application decides how long it stays loaded: fewer cold starts, with less memory, than a fixed time
  ([Serverless in the Wild](https://arxiv.org/abs/2003.03423)). It is cheap, and it needs many uses.
- **A plain feedback controller works at scale.** Senpai lowers the memory of a program until the
  kernel reports a little pressure, then backs off, and saved 20 to 32% of the memory
  ([Transparent memory offloading](https://engineering.fb.com/2022/06/20/data-infrastructure/transparent-memory-offloading-more-memory-at-a-fraction-of-the-cost-and-power/)).
- **Online tuning needs guard rails.** [OnlineTune](https://arxiv.org/abs/2203.14473) tries only settings that are
  probably safe, as a bad trial hurts the user it runs for.
- **Language models can propose settings, but cannot judge them.** [λ-Tune](https://arxiv.org/abs/2411.03500)
  and [GPTuner](https://arxiv.org/abs/2311.03157) let a model propose, and measure every proposal.
- **There is a bound without any learning.** Keeping something loaded until the wait has cost as much as loading
  it again is at most twice as expensive as knowing the future (the ski rental problem).

So: a fixed rule is hard to beat by much, a controller comes next, a histogram per workload after that, and a
language model belongs outside the loop.

## What is compared

All arms see the same simulated days, on the same machine ([the harness](../../scripts/benchmark/adaptive.py)):

| Arm | What it does |
| --- | --- |
| `off`, `balanced`, `aggressive` | What ballastd has |
| `tuned` | The best of 72 fixed settings, chosen on days that are not scored |
| `controller` | Balanced, but a stop that was regretted halves the share below which it acts, and a shortage adds two points |
| `learner` | Twelve counters per workload for the length of its pauses, which fade. It stops what is least likely to be missed. It starts from the figures of Aggressive |
| `advisor` | A local language model reads totals of days with the defaults and proposes fixed settings, five times. The best proposal is adopted only if it beats the defaults on days of its own. It is never in the loop |

A stop is *regretted* if the workload is needed again within 30 minutes. The score is the time people and
agents wait per day, plus 600 s for each time memory runs out and something is killed. The 600 s are a judgement, so
the ratios are also given for 0, 1800 and 3600 s.

## Rules

An arm is adopted only if it costs at least 10% less than its rival, with a 95% interval (paired by seed) that
does not reach above 1, and does not run out of memory more often. The controller and the advisor have to beat
the best fixed arm; the learner has to beat the better of that and the controller. The best fixed arm is chosen
on the scored days themselves, which favours the fixed ones. The rules are T1 to T11 in
[rules.json](../../scripts/benchmark/rules.json). The simplest arm that nothing beats by these rules wins, and
then nothing further is built.

## Had one of them won

- Off, Balanced, Aggressive and the settings under Advanced stay, and an adaptive mode is off until a user turns it on.
- An adaptive mode could only move the settings within their ranges. Every safety check of 0004 stays: proven idle, not
  pinned, asked again right before the stop, release verified.
- It would keep what it learns only if the user agreed to that: counts per workload, in the state directory, in a
  file that only the user can read. No prompt, address, name of a holder or time of day. Nothing leaves the machine.
- A language model proposes at most. A person applies the proposal, as with any other change.
