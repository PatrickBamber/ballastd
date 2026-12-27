# 0013: Saying who a reservation is for

Status: accepted, December 2026.

## Question

Several agents on one computer reserve memory. Over two days on one Mac, 67 reservations were made and none said which agent it was for: the
owner was `reserve-<pid>` of a process that had already ended. How can a person see that, without making it part of the decisions about memory?

## Decision

**A separate object, `identity`**, next to `owner` and `target`.

| | What it is | Who vouches for it | What it does |
| --- | --- | --- | --- |
| `owner` | A key to renew and release | The caller | Access |
| `target` | A cgroup, or a process and its start time | ballastd, on every sweep | Its use is credited |
| `identity` | Thread, run, job, program | The caller | It is shown; [0019](0019-queue-policies.md) also orders the queue by it |

`owner` could not take the thread: it is short, lower case and a key, while the thread IDs of T3 Code are long and hold `%` and `:`. If the
thread were the key, one job of a thread could release the memory of another.

**The client finds it, not the daemon.** Only the process that asks has the environment of its agent. The daemon says which variables to
read (`GET /ownership`), so one change counts for every client. A daemon without that route is older and gets no `identity`, as it refuses
unknown fields.

**Only names that were seen.** `T3CODE_THREAD_ID` was read inside real threads of T3 Code with Claude, Codex and Antigravity. T3 Code sets no variable for the
run, so there is no default for it. Other apps can be added in the settings.
`BALLAST_OWNER_THREAD`, which is read first, works with any harness; [0020](0020-harness-adapters.md) says what `bcoord` assumes.

**Never the command line.** Only the name of the program is kept, and only if it is a plain word.

**Not required by default.** Existing programs do not send it. `required = true` refuses a reservation without it.

## What it cannot do

- Prove anything. Any program of the same user can name any thread.
- Identify the caller of an MCP endpoint that several agents share. The agent has to say it.
- Make more memory available. Only a verified target does that. What it is worth was not measured here: over those two days no reservation had one.
