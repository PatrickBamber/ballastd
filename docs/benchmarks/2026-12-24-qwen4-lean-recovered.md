# Qwen4 with a lean vLLM configuration (recovered)

The measurement behind the published "62.1 to 33.7 GiB at about the same speed", made on
24 December 2026 with ballastd 0.5.3 during development. It is older than the
[methodology](METHODOLOGY.md): there were no rules beforehand, and nothing was repeated
under control. The files were found afterwards.

## What was compared

| | Original | Lean |
| --- | --- | --- |
| `--gpu-memory-utilization` | 0.50 | 0.30 |
| `--kv-cache-memory-bytes` | 10G | 4G |
| `--max-num-seqs` | default | 32 |
| `--engram-config` | default | disk offload |
| Charge in ballastd | 68 GiB | 40 GiB |

A person changed these settings. ballastd measured the result.

## What the data shows

- **Memory: supported.** 62.10 GiB before (one start), 33.61 to 33.69 GiB after (two starts).
- **Decode speed of one request: supported.** 40.9 against 39.8 to 39.9 tokens per second.
- **First token, short prompts: supported.** 0.06 s in both.
- **First token, prompts of about 9,000 tokens: not "the same".** 1.80 s before, 2.12 to 2.18 s
  after: 1.178 to 1.211 times as long. This would fail rule S2, which was written later.
- **Eight requests at once: no comparison.** 187 and 189 tokens per second after; the original
  configuration was not measured.

So "at about the same speed" holds for writing speed and short prompts. Long prompts took
longer.

## Limits

- One start of the original configuration and two of the lean one, with three short and two
  long requests in each pass.
- `base` was measured while the machine was short of memory. It is kept, but not compared.
- Memory and the parallel speed were copied from console output. Times were rounded to 0.01 s.
- The vLLM version and the image digest were not recorded.

A controlled repetition is designed in the
[methodology](METHODOLOGY.md#the-qwen4-comparison) and needs the owner's agreement, as the
model in use has to be stopped.

<!-- results: written by `python -m benchmark report`, do not edit -->

SHA-256 of the private raw data: `7312ccde108523a70425a0c69609787c30fbb8af296f686a35b70fcfd42c0d41`

## Figures

### recovered: arms

|  | configuration | gpu_gib | host_gib | total_gib | short_tps_median | short_ttft_s_median | long_ttft_s_median | parallel_tps |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| base | original | 36.24 | 24.13 | 60.37 | 25.9 | 0.34 | 7.11 | None |
| base2 | original | 36.24 | 25.86 | 62.1 | 40.9 | 0.06 | 1.8 | None |
| lean | lean | 29.04 | 4.57 | 33.61 | 39.9 | 0.06 | 2.18 | None |
| cold | lean | 29.04 | 4.6 | 33.64 | 39.9 | 0.06 | 2.12 | 187 |
| final | lean | 29.04 | 4.65 | 33.69 | 39.8 | 0.06 | 2.15 | 189 |

### recovered: against_base2

|  | decode_ratio | long_ttft_ratio | saved_gib |
| --- | --- | --- | --- |
| lean | 0.976 | 1.211 | 28.49 |
| cold | 0.976 | 1.178 | 28.46 |
| final | 0.973 | 1.194 | 28.41 |

<!-- end of results -->
