# 0018: No harness is assumed

Status: accepted, December 2026.

## Question

`bcoord` took its thread from `T3CODE_THREAD_ID` and woke it with `t3 thread send`. Both were defaults for one program. How can an
agent of any harness, the program that runs it, use submitted jobs, without `bcoord` guessing which one it is?

## Decision

**`jobs.harness` names it.** A harness answers two questions: for which thread does the caller work, and with which command is that
thread told that its job has ended.

| `jobs.harness` | Thread | Wake command |
| --- | --- | --- |
| `command` (default) | `jobs.thread_env` | `jobs.wake_command` |
| `none` | `jobs.thread_env` | none |
| `t3-code` | `T3CODE_THREAD_ID`, then `jobs.thread_env` | `t3 thread send {thread} {message}` |

**Neutral defaults.** `jobs.thread_env` is `BALLAST_OWNER_THREAD`, the variable that ballastd reads too. `jobs.wake_command` is empty.

**Polling is the fallback.** An unknown harness, or settings that make no usable command, mean that nobody is woken. That is no error:
`--wake` starts the job all the same, says why on stderr and points to `bcoord wait`. The wake command is a list of arguments, never a
shell line.

**Instructions for the agent.** `bcoord skill` prints them for any harness. `enable --skill claude-code|codex` writes them as before.

**An MCP server, `bcoord mcp`.** This changes [0011](0011-coord-add-on.md), which left it out. It uses stdio, with no port and no state,
and each tool runs the real `bcoord` command. The objection stands: an MCP tool can get around the approval that a harness asks for
before it runs a shell command. So `submit_job` is there only with `--allow-submit`, and it takes a list of arguments.

## What stays

- A `config.toml` that `bcoord enable` wrote before holds both T3 Code values, and works as before with `command`. Without a file, or
  without those keys, T3 Code users set `jobs.harness` to `t3-code`.
- ballastd's `[ownership] thread_env` stays `["T3CODE_THREAD_ID"]`. It is only read and runs nothing, and removing it would make
  `required = true` refuse reservations of current users. `BALLAST_OWNER_THREAD` comes first and works with any harness.

## What it cannot do

- Wake an agent of a harness that has no command for that. The agent asks with `bcoord wait`.
- Say that a message arrived. `wake: true` means that a command is set up for the job.
- Keep an agent from starting commands, once `--allow-submit` is given.
