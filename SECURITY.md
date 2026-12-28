# Security Policy

## Supported versions

`ballastd` is alpha software (`0.6.4`). Security fixes target the `main` branch
only.

## Reporting a vulnerability

Please do **not** open a public GitHub issue for security vulnerabilities.

Report privately via [GitHub Security Advisories](https://github.com/PatrickBamber/ballastd/security/advisories/new).
Include a clear description of the issue, reproduction steps or a minimal proof
of concept, and the commit hash or version affected.

## Security-relevant invariants

The following properties are enforced by code and tests; regressions in any of
them are treated as security bugs:

- **Loopback-only default bind:** binding any non-loopback address without
  configured bearer tokens is refused at startup (`ensure_bind_allowed`, exit 2).
- **Scoped bearer tokens:** tokens must be at least 16 characters, are compared
  with `hmac.compare_digest`, and `mutate` strictly implies `read`. Auth runs
  before request body parsing on all routes except `GET /health`, the static
  files of the web GUI (`/ui`, `/ui/assets/*`) and two steps of a sign-in (below).
- **Metrics:** the daemon asks a model server for figures only at the configured `http://`
  address on a loopback host, without credentials, redirects or proxies, and with limits on
  time and size. `GET /about`, `GET /activity`, `GET /host/live` and `GET /flight-recorder` need a token like every other route.
- **Linked machines** (nothing listens before you share a machine in its dashboard or run
  `ballast link listen`; `[api] links = false` switches all of it off): a separate TLS 1.3 listener that speaks nothing but the link protocol. It hears a client without an
  approved certificate only while an invitation is open, for at most 8 KiB and 5 seconds, and
  then only to redeem it. Every request is checked against the grant on disk and a fixed list of
  operations. The keys are files of the user only (on Windows: inside the user's profile). Connections that
  have not proven who they are count against small limits per host and in total, apart from those of approved
  dashboards. When all is full, the host with the most connections gives way. A flood from many addresses could still
  delay a dashboard, so listen on a LAN or VPN address, not on the
  internet. What to know before you grant control:
  - Without a token any local program has the API, so inviting and approving in the dashboard need one to be set.
    `ballast link` works without, as it needs the user's own files.
  - A dashboard machine that is taken over can use the links it has. On one without tokens, every local
    process can use them too, just as it can change that machine's own workloads.
  - A linked machine describes itself, so it could claim room or a running copy to be recommended. You
    always see its name and confirm.
  - Revoking ends access for every later request. A change that has begun runs to its end.
- **Tray icon:** `ballast tray` only sends requests, with the tokens every client uses, and
  listens on nothing. It never shows or logs a token, puts none in its start-at-login entry,
  and stops, evicts or drains only after a confirmation. The same goes for letting a dashboard in. If there is no token file it can
  have one made, private and with random tokens, when you start or protect ballastd from its menu. It never replaces one.
- **Signing a browser in from the tray:** the address of the page holds a random ID, never a token. The
  first page that claims the ID gets a number, and gets in only if the user agrees that the tray shows the
  same one. Its session has no more rights than the tray, is kept in memory as a hash, ends after 12 hours
  or with the daemon, and cannot sign in others. `POST /sign-in/claim` and `/sign-in/redeem` need no token,
  as the page has none yet; they read at most 1 KiB, and an address that fails 30 times within a minute has to wait.
- **Pairing a phone:** the QR code holds an address of this daemon and a random ID that works once and for two minutes,
  never a token. A signed-in dashboard can make one for no more rights than it has. The tray, which has a
  configured token, still has to confirm the number on the phone. The daemon listens nowhere else for it: if it is bound to
  loopback, there is no code. The page is plain HTTP, as the whole dashboard is, so on a shared network others could
  read the session of the phone. Use Tailscale or another VPN there.
- **Web GUI:** its files are identical for every caller and never contain a token.
  They are sent with a Content-Security-Policy that allows only the daemon's own
  scripts and styles and forbids framing. The browser keeps the token in
  `sessionStorage` only.
- **No state changes from web pages:** every method but `GET`, `HEAD` and `OPTIONS`
  is refused (403) if its `Origin` is a foreign page, with or without tokens. Loopback
  hosts are not foreign. With tokens, neither is the address that the request itself
  names in `Host`, nor an exact entry of `[api] allowed_origins`; a valid token is checked
  before that and is always required, and a browser never adds it by itself. Without tokens
  neither exception exists, and the daemon refuses to start with `allowed_origins`.
  Without tokens a non-loopback `Host` over TCP is refused as well (DNS
  rebinding). `GET` routes are read-only and are not checked: a daemon without
  tokens can be read by any local process, and by a page that rebinds its name.
- **Strict input validation:** every HTTP request, TOML config, and MCP tool
  argument model forbids unknown fields (HTTP 422 / MCP `isError`).
- **Argv-only execution:** workload drivers invoke argv lists directly; there
  is no shell mode.
- **Fail-closed state & containment:** the daemon holds an exclusive lock on
  `state_dir`, rejects symlinked or tampered state files, verifies process
  identity (`boot_id`, `pid`, `start_time_ticks`, `cgroup_path`), and credits
  memory back only after verified cgroup drain and a fresh probe sweep. On Windows
  the scope is a Job Object instead of a cgroup, and links are rejected, but the
  owner and access rights of `state_dir` are not checked: keep it inside your
  user profile.

## Repository security

Secret scanning with push protection is enabled on this repository, so pushes that
contain known secret formats are blocked. Dependabot security updates are enabled
as well.
