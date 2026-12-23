# 0001: The tray icon uses Python with pystray and Pillow

Status: accepted, December 2026.

## Question

`ballast tray` shows an icon, a menu and a few dialogs, and calls the HTTP API every
5 seconds. Should it be Python with pystray and Pillow, or a single binary written in Rust,
directly or with Tauri?

## Measurements

The same small app in each stack: one icon, a menu, one `GET /health` every 5 seconds.
Windows 11 x86-64, release builds, median of 3 runs, memory after 30 seconds.

| | pystray + Pillow | Rust (`tray-icon`, `ureq`) | Tauri 2 |
| --- | --- | --- | --- |
| Added on disk | 14.4 MiB | 0.96 MiB (0.70 optimised for size) | 8.7 MiB |
| Private memory | 21.3 MiB | 1.7 MiB | 2.2 MiB |
| Working set | 51.1 MiB | 10.9 MiB | 13.6 MiB |
| CPU time in 60 s | 16 ms | 16 ms | 16 ms |
| Time to the icon | 0.38 s | 0.05 s | 0.05 s |
| Third-party packages | 3 | 75 crates in the build | 209 crates in the build |
| Clean build | none | 41 s | 105 s |

Python itself is not counted, as ballastd needs it anyway. The Python app runs as two
processes on Windows (the environment's starter and the interpreter); the figures are their
sum. No server answered during these runs, and Tauri had no window, so it started no WebView.

The finished `ballast tray` on Linux arm64 (GNOME 46): 49 MiB proportional memory, of which
35 MiB are its own, and 30 ms of CPU time in 45 seconds. Versions: pystray 0.19.5,
Pillow 13.0.0, tray-icon 0.29.0, Tauri 2.13.1, Rust 1.100.1.

## Comparison

| | pystray + Pillow | Rust or Tauri binary |
| --- | --- | --- |
| Install | One more word in the command that installs ballastd: `ballastd[tray]` | A download per system and processor, five at least |
| Trust | The source that is installed is the source in the repository | Windows and macOS warn about unsigned programs; signing needs paid certificates and a release pipeline that holds secrets |
| Token and address lookup | The code that `ballast` uses | A second implementation to keep equal and safe |
| Linux | PyGObject and AppIndicator from the distribution, which pip cannot install | GTK and AppIndicator libraries as well |
| Tests and checks | The existing ones | A second toolchain in CI |
| Dependency updates | Dependabot, two entries | Dependabot, but hundreds of crates |

## Decision

Python with pystray and Pillow. Rust is far smaller, and wins every measurement. But the
difference, about 20 to 35 MiB on machines that ballastd manages in tens of GiB, matters less
than a second implementation of the token rules, unsigned binaries and a second toolchain.

- It is an optional extra. The daemon installs and imports none of it; the release check
  proves that.
- Both packages are used: pystray for the icon and menu, Pillow because pystray takes its
  icon as a Pillow image.

## Consequences

- pystray has gaps that `tray/desktop.py` closes: it is not safe to change an open menu on
  macOS and Windows, and it has no dialogs. The version is therefore limited to `<0.20`.
- GNOME needs the AppIndicator extension, as with any of the stacks. `/ui` is the way
  without it.
- Look again if ballastd ever ships signed binaries for other reasons.
