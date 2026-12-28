# 0023: Pairing a phone, and tokens without a terminal

Status: accepted, December 2026.

## What was asked

A phone should open the dashboard without anybody typing a token. And whoever starts ballastd from the tray should never need a
terminal, or the file with the tokens.

## Pairing a phone

| Option | Problem |
| --- | --- |
| Token in the QR code | Whoever sees the screen, or a photo of it, has it for good |
| A session in the QR code | The same for 12 hours |
| **A one-time ID in the QR code, and a number that the user compares** | One more click, in the tray |

It is the sign-in of [0009](0009-supervision-and-sign-in.md) with two differences.

**Who begins it.** A page that is signed in may, not only a configured token. It can ask for no more than it may do itself, so a
read-only page never makes a code that gives control. This does not let a session extend itself: only a
configured token, so the tray, sees the number and agrees. The dashboard is told how far the phone is, but not its number, so
a page alone cannot finish the pairing. The phone can be given less than the page has; viewing only is the default.

**How the tray learns of it.** The tray did not begin it, so it asks `GET /phone-pairing` with each refresh, and once a second while
a code is open.

**Where the phone goes.** Only the daemon knows where it listens. A fixed address is used as it is. With a wildcard it is each private address
of this computer, those of Tailscale first. The `Host` header is never used, as the caller chooses it. A daemon on loopback says
that no phone can reach it. It does not open a port for that: this stays a choice of whoever runs it.

**Limits.** 2 minutes as for every sign-in, which is enough to find the phone and short enough for a photo of the screen to be worthless. One code
for each page, a new one replaces it. 8 at a time for clients with the same rights, apart from the 16 of the tray. 20 new ones a minute
for each caller. 30 failed claims or redemptions a minute for each address; a page that waits for its answer does not count.
An ID has 144 random bits and a claim 256, so this limits noise more than guessing. The programs of one computer, and all
clients behind one proxy, share an address: one that keeps failing can hold up the sign-ins of the others.

**No encryption.** The daemon speaks HTTP. Over Tailscale the network encrypts, on a home network it does not. The dialog
says so.

**The QR encoder** is our own, about as long as the glue for a library: byte mode, correction level M, versions 1 to 10. A
code never leaves the page, and there is no build step or licence to look after.

## Tokens without a terminal

The tray runs the same `ballast service install --create-tokens` as before, now in every case in which it starts a daemon that has no
token. Writing the file alone would not do: the commands of launchd and Windows only name a token file that was there when the service was made.

A daemon that already runs without tokens is left as it is. Its dashboard needs none, and tokens need a restart, which ends all workloads on
Windows. The menu offers it, with a confirmation.

A token file is never replaced, also not a damaged one: other programs may use its tokens. The menu says what is wrong with it.
