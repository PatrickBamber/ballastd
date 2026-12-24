# 0009: Keeping the daemon running, and signing in from the tray

Status: accepted, December 2026.

## What went wrong

On a Windows machine the daemon ran in a script in a console window. Closing that window ended both, and nothing
started them again. The tray showed a red icon but could not help. Its "Open dashboard" led to a page that asked
for a token, without saying which one.

## Who restarts the daemon

| System | Choice | Instead of |
| --- | --- | --- |
| Linux | systemd, `Restart=always` | `on-failure`, which leaves a daemon down that ended without an error |
| macOS | launchd, `KeepAlive` | Restarting only after a crash |
| Windows | A scheduled task of the user that starts `ballastd.supervisor` with `pythonw.exe` | A Windows service, which needs an administrator and runs as another user; the tray, which need not run |

The Windows task starts at logon and looks every minute whether the supervisor still runs. The supervisor starts
the daemon again after 2 seconds, and later after up to a minute if it keeps failing. The two share a Job Object,
so neither is left behind alone, and there is no window to close. The daemon gets a console without a window,
which it needs to ask workloads to stop. Its output goes to `ballastd.log`, with one older file. A stop by the
user (`ballast service stop`) disables the task, as it would start again within a minute otherwise.

Restarting ends no workload on Linux and macOS. On Windows, workloads end with the daemon, as before.

The tray looks at the daemon of its own computer, also when it watches another one. If that daemon is installed as
a service but does not answer, the menu says so and offers **Start**.

## Signing in from the tray

| Option | Problem |
| --- | --- |
| Token in the address | It ends up in the browser's history and in logs |
| Single-use code in the address | Better, but other programs can read it from the command line and use it first |
| **Code in the address, and a number that the user compares** | One more click |

The tray asks the daemon for a sign-in and opens the page with its ID. The page claims the ID and shows six digits.
The tray shows the digits that the daemon names and asks whether they are the same. Only then does the page get a
session: a random token of its own, with the rights of the tray's token, for 12 hours or until the daemon
restarts. A program that takes the ID first gets other digits, and the page says that somebody was faster.

A session cannot sign in another browser, and nobody with fewer rights than a sign-in can look at it, answer it or
use up its places.

The page can also be opened without the tray. It then says which computer it belongs to and where that one keeps
its tokens.
