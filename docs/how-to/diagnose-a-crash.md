# How to diagnose a Mac that crashed

ballastd keeps a small log of memory figures on the disk, so that you can see after a restart what
the memory looked like before a kernel panic.

## 1. Find it

`<state_dir>/telemetry/host.jsonl` is the current file, `host.1.jsonl` the one before, and so on. Each
line is one JSON object. `state_dir` is in your `ballastd.toml`.

## 2. Find the end

```sh
grep -h '"kind":"start"' host*.jsonl
```

A `start` line without a `stop` line before it means that the daemon did not end cleanly. The lines
right before it are the last ones before the crash. The very last one can be cut off.

## 3. Read the figures

| Field of a `sample` line | A Mac that is about to stop |
| --- | --- |
| `pressure` | `critical` |
| `compressor_segments_used` / `compressor_segments_limit` | close to 1 |
| `swapfiles`, `swap_used_bytes` | grow from line to line |
| `disk_free_bytes` | close to 0: swap cannot grow |
| `signals_refusing` | which limits of the guard were reached |

A field that is missing was not measured. It is never 0 instead.

`programs` lines name the largest programs that ballastd did not start, with their number of
processes and their resident memory added up (an upper bound). `decision` lines say what ballastd
did, for example `guard.refuse`.

## What is never in it

Arguments, paths, user names, owners, labels, ids, addresses and tokens. A program name that looks
like one of these is written as `[redacted]`. Read the file before you share it all the same.

## Change it

```sh
ballast advanced set telemetry_interval_s=5 telemetry_files=8
ballast advanced set telemetry_log=off
```

All settings: [Advanced settings](../reference/advanced-settings.md).
