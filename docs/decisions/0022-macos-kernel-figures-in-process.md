# 0022: macOS figures come from the kernel in the daemon, and never from a cache

Status: accepted, December 2026.

## Context

Since 0.6.4 a `POST /reservations` on macOS started 11 programs one after the other: `sysctl` and `vm_stat` for each of
the two checks of the guard ([0021](0021-macos-pressure-guard-and-crash-log.md)), and seven more for the sweep between
them. Each takes 2 to 3 ms, which was nearly the whole time of the request. The database took less than 0.1 ms.

## Decision

**Read less expensively, not less often.** `sysctlbyname` gives the same figures as `/usr/sbin/sysctl` in microseconds.
The guard still reads every signal at each check, before and after the sweep, and remembers none. So there is no age of
a figure to bound, no setting for it, and nothing old to admit on.

- A key that is absent, unreadable, negative or of another size is handled as before: `unsupported` only for the
  compressor keys that a version of macOS may lack, else an error, which refuses.
- Swap-outs come from `vm.compressor.swapper.swapouts_total`, the counter that `vm_stat` prints as `Swapouts`. A macOS
  without that key is asked with `vm_stat`. A key that is there and unreadable refuses.
- What no signal rests on (`mem_available`, the size of the compressor) still takes a `vm_stat`. It is read for the
  status and the crash log, not for an admission.

**Readings overlap.** A look for the crash log takes a run of `vm_stat`, and an admission can overtake it. The rate of
writing to swap goes by the time at which a reading began, and an older one changes nothing. Before, it could make the
guard forget the rate for a second and admit while the Mac was swapping.

**`host_statistics64` is not used.** It has every counter of `vm_stat` in one call, but macOS limits how often other
programs may ask. In a test with a call every 7 ms, 6 to 9 answers of a second were new; for the rest of the second the
same old copy came back, with no error. `sysctlbyname` gave new figures throughout, and so does `vm_stat`, as it is
part of the system.

**A sweep starts `vm_stat` twice**, before and after it measures. No `sysctl` key has the inactive pages, which one of
the three estimates of the available memory needs.

## Consequences

- With `heavy_watch` on, an admission still runs `ps`, twice.
- The two runs of `vm_stat` are now most of what a reservation takes. Fewer would mean an older or a weaker estimate.
