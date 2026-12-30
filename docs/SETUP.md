# Setting up ballastd

One daemon per computer. By default it listens only on that computer and needs no account,
no root or administrator, and no open port.

1. [Install](#1-install) for your machine: [Windows AMD](#windows-with-an-amd-card),
   [Windows NVIDIA](#windows-with-an-nvidia-card), [Mac](#mac-apple-silicon),
   [DGX Spark](#nvidia-dgx-spark), [other Linux](#other-linux)
2. [Tell it what you run](#2-tell-it-what-you-run)
3. [Connect an agent](#3-connect-an-agent)
4. [Tokens and access](#4-choose-who-can-reach-it)
5. [Tray icon](#5-add-a-tray-icon)
6. [Change or remove it](#6-change-or-remove-it)
7. [Keep it running](#7-keep-it-running)
8. [Link your machines](#8-link-your-machines)

| File | What it holds |
| --- | --- |
| `~/.config/ballastd/ballastd.toml` | Memory pools, workloads, address and port. No secrets |
| `~/.config/ballastd/ballastd.env` | Tokens, only if you want them |
| `~/.config/ballastd/links/` | Keys of linked machines, made by ballastd |

On Windows `~` is `%USERPROFILE%`. If `$XDG_CONFIG_HOME` is set, the files are in
`$XDG_CONFIG_HOME/ballastd` instead. Keep them out of version control.

Just looking? `ballast demo` runs made-up machines with no configuration.

## 1. Install

You need Python 3.11 or later and [uv](https://docs.astral.sh/uv/):

```sh
uv tool install "ballastd[links,tray]"
```

`links` lets you link machines and `tray` adds the icon next to the clock. Leave out what you
do not want. `pipx install "ballastd[links,tray]"` works too. To install a tagged version from the repository
instead of PyPI, with Git: `uv tool install "ballastd[links,tray] @ git+https://github.com/PatrickBamber/ballastd@v0.7.0"`.
If `ballast` is not found afterwards, run `uv tool update-shell` and open a new
terminal.

`ballast init --detect` only reads your hardware and writes a configuration that fits it.
`ballast doctor` changes nothing and says what is missing.

### Windows with an AMD card

Daemon and GPU verified on Windows 11 with a Radeon RX 9070 XT.

1. Use a Python from python.org or one that uv installs. **Not the Microsoft Store's**:
   ballastd refuses to run workloads on it. `uv python install 3.12` gets one, and
   `uv tool install --python 3.12 "ballastd[links,tray]"` uses it.
2. In PowerShell:

   ```powershell
   ballast init --detect -o "$HOME\.config\ballastd\ballastd.toml"
   ballast doctor --config "$HOME\.config\ballastd\ballastd.toml"
   ballast service install
   ballast status
   ```

3. Open `http://127.0.0.1:7433/ui`.

Your card gets its own pool, `gpu0-vram`, next to `ram`. Workloads end when the daemon stops.
If `ballast service` does not work for you on Windows, run
`ballast serve --config "$HOME\.config\ballastd\ballastd.toml"` in a window instead.

### Windows with an NVIDIA card

The same steps as for AMD. Windows reads the card's memory through the registry and
performance counters. Tests of 0.6.3 on a Windows 11 laptop with an RTX 3080 showed that
free VRAM could read high and that admission did not check the Windows commit limit. 0.6.4 has fixes
for both (#37), which still have to be verified on that laptop. Until then, check which GPU each pool
represents, compare free VRAM with `nvidia-smi` before sizing a job, and look at **Committed** in
Task Manager too.

### Mac (Apple Silicon)

Verified on a MacBook Pro (M2 Pro, 16 GiB). `ballast status` shows swap use and memory
pressure, and a [guard](REFERENCE.md#macos) refuses new work while macOS itself is short of memory.
The guard is on by default. It only gates work that asks ballastd for admission, and never
kills a program that ballastd did not start.
When you run `ballast reserve --wait 30 2GiB -- ./job`,
the request can wait up to 30 seconds for room. The daemon credits measured private
memory of the command and its descendants once against the hold.

```sh
ballast init --detect -o "$HOME/.config/ballastd/ballastd.toml"
ballast doctor --config "$HOME/.config/ballastd/ballastd.toml"
ballast service install
ballast status
```

CPU and GPU share one pool, `unified`. Metal memory that does not show as resident memory
stays charged, so keep a generous `floor_bytes`. See
[macOS in the reference](REFERENCE.md#macos).

### NVIDIA DGX Spark

Verified on a GB10. The same four commands as for the Mac. CPU and GPU share one pool,
`unified`, and ballastd adds each process's GPU memory to what it uses.

- Check that `nvidia-smi` works for your user.
- To run models in containers, your user needs access to the Docker socket, and each such
  workload sets `driver = "docker"`. Pull the image first. See
  [container workloads](REFERENCE.md#container-workloads).
- On a machine without a desktop session, run `loginctl enable-linger $USER` so that the
  service stays after you log out.

### Other Linux

Needs cgroup v2 and systemd (user session).

```sh
config="${XDG_CONFIG_HOME:-$HOME/.config}/ballastd/ballastd.toml"
ballast init --detect -o "$config"
ballast doctor --config "$config"
ballast service install
ballast status
```

A graphics card gets its own pool, such as `gpu0-vram`, next to `ram`. On a discrete NVIDIA
card support is tested in CI only. **AMD on Linux has never run on real hardware**: it is
tested with synthetic fixtures only. Check the figures of `ballast status` against what your
GPU tools say, and see [the checklist](verify-ballastd.md#8-amd-gpus-pending-hardware-verification).

To try anything without launching programs, set `driver = "fake"` or use
`ballast serve --config FILE --fake`.

## 2. Tell it what you run

Add each heavy program to `ballastd.toml`, with the most memory it needs:

```toml
[[workloads]]
name = "my-model"
charges = { host = "8GiB" }
[workloads.launch]
argv = ["/usr/bin/my-server", "--port", "8080"]
```

`argv` is a list, never a shell line. `charges` names memory domains, the
`[[topology.domains]]` in your file. `host`, the computer's own memory, is always there. A GPU
has one of its own, such as `gpu0`. For a program that needs 8 GiB on it and 2 GiB of the
computer's, write `charges = { gpu0 = "8GiB", host = "2GiB" }`.

On Windows name the program itself, not a `.bat` or `.cmd` file.

Then check the file, restart the daemon and ask what would happen:

```sh
ballast config check ~/.config/ballastd/ballastd.toml
ballast service install      # restarts it with the new file
ballast plan my-model        # changes nothing
```

On Windows a restart ends the workloads that run.

## 3. Connect an agent

```sh
ballast mcp config --client claude-code   # or codex, cursor, generic
```

This prints an entry to paste into the client. It has no address and no token: `ballast mcp` finds
the daemon of this machine, with the `port` of your file, and its token file (below). If
`BALLAST_URL` is set, such as for an SSH tunnel to another machine, the entry is for that one.
Plugins are described in [PLUGINS.md](PLUGINS.md).

The token file is only for the daemon of this machine, so an entry with `--url` never uses it. To name
a daemon by its address, add `--token-env LOCAL_BALLASTD_TOKEN`, or `--no-token` if it has no
tokens. The entry then names that variable, but never contains the token. Set it where the
agent starts, for example in the shell you start it from:

```sh
export LOCAL_BALLASTD_TOKEN="$(sed -n 's/^BALLASTD_MUTATE_TOKEN=//p' \
  "${XDG_CONFIG_HOME:-$HOME/.config}/ballastd/ballastd.env")"
```

An agent that should only look needs no more than the `BALLASTD_READ_TOKEN`.

### Coordinate external jobs

Restart the client and call `get_status` to verify MCP. For shell jobs you can also
install [bcoord](../packages/coord/README.md) from the root of a checkout:

```sh
uv tool install ./packages/coord
bcoord enable
bcoord status
bcoord run --class batch --mem 2G -- ./build.sh
```

Replace `./build.sh` with your command. With `ballast` on the path and the daemon
running, `--mem` takes a reservation without eviction. Skip a separate MCP reservation
for that same job. Without the daemon, `bcoord` checks available memory itself.
Use `bcoord disable` to turn coordination off.

## 4. Choose who can reach it

| You want | Do this |
| --- | --- |
| Only this machine (default) | Nothing |
| Only this machine, but not every local program | Set tokens |
| One dashboard for several machines | [Link them](#8-link-your-machines). No tokens needed for the link |
| The command line or an agent from another machine | An SSH tunnel, or tokens and `host` under `[api]` |

### Tokens

There are two scopes. `BALLASTD_READ_TOKEN` shows the state. `BALLASTD_MUTATE_TOKEN` can also
start, stop, reserve and drain. This makes one of each **without printing them**, and restarts the
service with them. It is the same on Linux, macOS and Windows:

```sh
ballast service install --create-tokens
```

They are in `ballastd.env` next to `ballastd.toml`: `~/.config/ballastd/ballastd.env`, on Windows
`%USERPROFILE%\.config\ballastd\ballastd.env`. Each computer has its own. A file that is there
already stays as it is. ballastd reads it only if nobody but you may open it (on Windows also
`SYSTEM` and the administrators). If it refuses the file on Windows, remove the access of others:

```powershell
icacls "$HOME\.config\ballastd" /inheritance:r /grant:r "${env:USERDOMAIN}\${env:USERNAME}:(OI)(CI)F" "*S-1-5-18:(OI)(CI)F" "*S-1-5-32-544:(OI)(CI)F"
```

Then check that `status` needs a token, and that `ballast status` still works in a new
terminal (it reads the file itself):

```sh
curl -i http://127.0.0.1:7433/status     # answers 401
ballast status
```

**To rotate**, delete `ballastd.env` and run the same command again: it makes two new tokens and
restarts the daemon.
Then give the new ones to other clients and agents. Browsers that were signed in have to sign
in again. To change over without a gap, write two comma-separated tokens for a scope, run
`ballast service install`, move clients, then remove the old one.

### Sign a browser in from the tray

With tokens, do not copy them into the browser. Choose **Open dashboard** in the tray menu. The
page opens and shows a six-digit number. The tray asks you about the same number. If both match,
confirm. If they differ, or the page shows none, cancel and open it again from the tray.

Nothing secret goes into the address. The browser gets the same rights as the tray, for up to
12 hours or until the daemon restarts. You have two minutes to confirm.

You can also paste a token by hand, under **Advanced: use a token**. In a read-only page it is in **Settings**.

### Pair your phone

The daemon has to listen on an address that the phone reaches: see `host` under `[api]`. Tailscale is best, as the page
itself is not encrypted. Then open **Settings** in the dashboard, choose **Pair phone** and scan the code. The phone shows a
six-digit number, and the tray of the computer that runs ballastd asks for it. Confirm if both match. The code works
once, for two minutes.

### From another machine, through a tunnel

Nothing changes on the daemon's side. On your side use a port of its own, so that the server is
not mistaken for a daemon on the machine you sit at:

```sh
ssh -N -o ExitOnForwardFailure=yes -L 127.0.0.1:17433:127.0.0.1:7433 you@your-server
```

If that ends at once because the port is taken, pick another one. Do not go on without it, or
whatever has the port gets your token. Then, in another terminal:

```sh
unset BALLAST_UDS BALLAST_TOKEN BALLASTD_TOKEN BALLASTD_READ_TOKEN BALLASTD_MUTATE_TOKEN
export BALLAST_URL=http://127.0.0.1:17433
export BALLASTD_TOKEN=<one of the tokens>   # only if the server has any
ballast status
```

`http://127.0.0.1:17433/ui` shows the server, too. With `BALLAST_URL` set, `ballast` never
sends the tokens in your own `ballastd.env`, and the first line makes it forget those of another
daemon. From now on commands in this terminal that ask a daemon ask the server. `ballast
service`, `init` and `calibrate` are always about the machine you sit at.

This is also the way to use the web GUI remotely if the server has no tokens: it then refuses
changes from pages that were not opened on a loopback address.

### From another machine, directly

1. Set tokens first. Without them the daemon refuses to start on any address but loopback.
2. In `ballastd.toml`, set the address to listen on. Prefer one interface, such as your VPN's,
   to `0.0.0.0`, which means all of them:

   ```toml
   [api]
   host = "<address of this machine>"
   port = 7433
   ```

3. Run `ballast service install` again, and allow the port in your firewall, only for the
   network that needs it. ballastd never changes firewall, VPN or SSH settings.
4. On the other machine, set `BALLAST_URL=http://<address or name>:7433` and `BALLASTD_TOKEN`
   as above, after the `unset` line, or open `http://<address or name>:7433/ui`. If an action
   says "origin not allowed", a proxy changes the `Host` header: add the address your browser
   shows, without a path, and restart the daemon:

   ```toml
   [api]
   allowed_origins = ["https://ballast.example"]
   ```

For an agent on the other machine:

```sh
ballast mcp config --client claude-code --transport streamable-http \
  --url http://<address or name>:7433 --token-env SERVER_BALLASTD_TOKEN
```

ballastd speaks plain HTTP, so a token can be read by whoever can read the traffic. Use a
network that encrypts (a VPN such as WireGuard), or a reverse proxy with TLS in front of the
loopback address. Do not expose the port to the internet.

## 5. Add a tray icon

Optional. `ballast tray` shows the daemon's state next to the clock, on this machine or for the
one that `BALLAST_URL` names. It needs a graphical session.

| Icon | Meaning |
| --- | --- |
| Green; on macOS white or black, like the other icons | Healthy |
| Amber | A memory pool has less than 10% headroom or was not measured, or this computer's daemon is not running |
| Red | The daemon it shows is down, not ready, or needs another token |

The menu lists each pool's headroom, the largest model loaded, workloads and leases. Stop, evict
and drain ask first. It also:

- opens the dashboard and signs the browser in,
- shows requests of dashboards that ask to link with this computer,
- offers **Start ballastd on this computer** when the local daemon is down and was installed with
  `ballast service install`.

**Windows and macOS:** the `tray` extra in step 1 is all you need. If you do not see the icon,
look behind the arrow in the taskbar or menu bar.

**Linux:** the icon needs PyGObject and AppIndicator from the distribution, so give the tray an
environment that sees the system's Python packages (3.11 or newer). On Debian and Ubuntu:

```sh
sudo apt install python3-venv python3-gi gir1.2-gtk-3.0 gir1.2-ayatanaappindicator3-0.1
python3 -m venv --system-site-packages ~/.local/share/ballast-tray
~/.local/share/ballast-tray/bin/pip install "ballastd[tray]"
~/.local/share/ballast-tray/bin/ballast tray
```

**GNOME** shows no tray icons by itself. Ubuntu comes with the extension that adds them; on
other systems install
[AppIndicator Support](https://extensions.gnome.org/extension/615/appindicator-support/).
Without it the dashboard at `/ui` shows the same and more.

**Without a terminal:** on a computer without `ballastd.toml` the icon is amber and its menu has
**Set up this computer**. After you confirm, it does steps 2 and 3 for you: it writes the
configuration for the memory it finds, makes the token file, and installs and starts the service.

To find it in the menu of programs (Start menu, `~/Applications`, or the application menu), and
to start it at every login, with the same `ballast`:

```sh
ballast tray shortcut install    # or remove, status
ballast tray autostart enable    # or disable, status
```

On Linux both commands refuse if the system packages of the tray are missing, and say which.
If something is in the way, such as a service that ballast did not make or a `ballastd.toml` that
is a broken link, the menu says so. The tray never replaces or removes it.

Neither entry holds an address or a token. The tray finds both as `ballast status` does.

## 6. Change or remove it

- Address, port, pools, safety floors (`floor_bytes`), workloads and limits are all in
  `ballastd.toml`. `ballast config check FILE` reports mistakes and unknown keys.
- `state_dir` is relative to the config file unless it is absolute.
- Upgrade: `uv tool upgrade ballastd` or `pipx upgrade ballastd` (one pinned to a tag: install again with `--force`), then `ballast service install` with the same options as
  the first time (only the token file is remembered). On Windows run `ballast service stop`
  first. That ends running workloads.
- Remove, Linux and macOS: quit the tray, `ballast tray autostart disable`, `ballast tray shortcut remove`,
  `ballast service uninstall --drain`, `uv tool uninstall ballastd`, then delete
  `~/.config/ballastd`.
- Remove, Windows: quit the tray, `ballast tray autostart disable`, `ballast tray shortcut remove`, `ballast drain --close`,
  `ballast service uninstall`, `uv tool uninstall ballastd`, then delete
  `%USERPROFILE%\.config\ballastd`.

## 7. Keep it running

`ballast service install` starts the daemon at login and brings it back if it stops.

| System | How | Comes back | Logs |
| --- | --- | --- | --- |
| Linux | systemd user unit | `Restart=always` | `journalctl --user -u ballastd` |
| macOS | launchd LaunchAgent | `KeepAlive` | `~/Library/Logs/ballastd/ballastd.out.log`, `ballastd.err.log` |
| Windows | Task Scheduler task `ballastd`, with a supervisor | At logon, checked every minute | `%USERPROFILE%\AppData\Local\ballastd\ballastd.log` |

```sh
ballast service status    # exits 0 only when it runs
ballast service stop      # until `start`, or your next login (Windows: until `start`)
ballast service start
```

`--dry-run` or `ballast service print` show what would be installed. On Linux and macOS a stop
leaves workloads running and the next start takes them over. On Windows they end with the
daemon.

If the daemon is down, the tray offers **Start ballastd on this computer**. Without a service it asks first, and then
installs one. If there is no token file, it makes a private one with random tokens. For a daemon that runs without
tokens the menu has **Protect ballastd with a token**, which restarts it; on Windows this ends its workloads. A token file that
is there is never replaced.

More in the [reference](REFERENCE.md#running-as-a-service).

## 8. Link your machines

One dashboard can show your other computers. Each keeps its own daemon, which alone decides what
runs there. Both need the `links` extra and a running daemon.

One computer is **shown**, the other has the **dashboard**. A link goes one way; once it is
there, [the way back](#see-each-other) needs no second invitation. You do not need to edit any
file.

### In the dashboard

1. On the computer to be seen, open its dashboard. **Settings > Machines > Share this
   machine**. Choose the address the other computer can reach (a Tailscale address is listed
   first) and the port (7435). **Create invitation** and copy it. It works once, for 5 minutes,
   and is private: send it only to yourself.
2. On the computer with the dashboard: **Settings > Machines > Add a machine**. Paste the
   invitation, give it a name, and **Connect**.
3. Compare the **key** shown on both. Approve on the first computer: in its dashboard, or in its
   tray menu. Choose **viewing** or **full control**. Approval must happen within 5 minutes.

Sharing and approving need a token to be set on that computer (`ballast service install
--create-tokens`) and full control of it. Without a token any program there could let others in. The
command line works without one.

If the port cannot be reached, a firewall probably blocks it. Windows does that for programs
without a rule. Allow the port for that network only.

### See each other

On the computer with the dashboard, let the other one see it too. In its dashboard under
**Settings > Machines**, or with:

```sh
ballast link share-back <fingerprint> --control --address <this computer's address>
```

`<fingerprint>` is the other computer's (`ballast link list`). `--control` also lets it change
this one; leave it out for viewing. `--address` is needed once, if this computer does not listen
yet; restart ballastd after that. If you may change the other computer, it accepts at once. If you
may only view it, somebody there has to accept (`ballast link proposals`, then
`ballast link accept <id>`), and you run the command again.

With three or more computers, one that is linked both ways, with full control, to two others can
introduce them: `ballast link introduce <fingerprint> <fingerprint>`. Each of the two then shows
the other's name and fingerprint. Compare it, and approve on each (`ballast link proposals`,
`ballast link accept <id> [--control]`). Nothing is linked before both have.

### With Tailscale

Tailscale works as is: choose the Tailscale address when you share the machine.

If you would rather have the daemon listen on loopback and let `tailscale serve` pass the port
on, do this on the computer to be seen:

```sh
ballast link listen 127.0.0.1 7435
ballast service stop
ballast service start
tailscale serve --bg --tcp 7435 tcp://127.0.0.1:7435
```

Then share it in the dashboard (or with `ballast link invite --address NAME`) and give the
computer's Tailscale name or address, not `127.0.0.1`. Your whole tailnet then reaches the port,
as far as its access rules allow, and all machines share the limit on new connections. Never use
`tailscale funnel`, which is public.

### Without a screen: the command line

On the computer to be seen:

```sh
ballast link listen 192.0.2.10 7435   # its own LAN or VPN address
ballast service stop                  # restart so that it listens
ballast service start
ballast link invite                   # prints the fingerprint and two forms of the invitation
```

The long text (`ballast-link-...`) is for **Add a machine** in a dashboard. If the dashboard
computer has no screen either, run this there with the short code:

```sh
ballast link connect 192.0.2.10 7435 --name studio --fingerprint <fingerprint>
# It asks for the invitation: type the short code, or pipe it in.
```

It prints the dashboard's fingerprint. Compare it on the first computer and approve:

```sh
ballast link pending
ballast link approve <fingerprint>             # viewing
ballast link approve <fingerprint> --control   # also start, stop and drain
```

On Windows, stopping the service ends running workloads.

`ballast link` reads `links_dir` from the default `ballastd.toml`. If your daemon uses another
configuration, pass `ballast link --directory DIR ...`.

### When a machine shows as offline

| Shown | Meaning | What to do |
| --- | --- | --- |
| Not running | Something answered at the address, but ballastd did not | On that machine: the tray's **Start**, or `ballast service start` |
| Can't be reached | Nothing answered | Check that it is on, on the same network or VPN, and that its firewall and the access rules of the VPN let the link port in. If its address changed, share back again from there, or pair again |
| Blocked from here | Nothing answered, although that machine asked this one for something in the last five minutes, after it could not be reached any more | Something probably blocks connections that start here: look at its firewall and the access rules of the VPN, such as the access controls of Tailscale. Its address may also have changed |
| Too slow | It did not answer in time | It may be busy or on a poor connection. The page keeps trying |
| Access revoked | That machine no longer lets this dashboard in | Its approval was revoked or expired. Pair again |
| Identity changed | Another ballastd answers at that address | It was set up again, or the address belongs to another machine. Pair again only if you know why |
| Waiting for approval | The request is not approved yet | Approve it there, within 5 minutes |
| Link broken | The link does not work for another reason | Pair again. If that fails, read this machine's ballastd log |

While a machine is offline its last figures stay with a warning and its controls are off. If a
change is under way and the answer is lost, the outcome is shown as unknown; check on that
machine before you try again.

### Manage links

In **Settings > Machines** you can remove a machine from the dashboard, or revoke or limit a
dashboard on the machine it sees. From the command line:

```sh
ballast link list
ballast link unlink <fingerprint>       # both directions, and tell the other machine
ballast link revoke <fingerprint>       # on the shown machine, at once: take access back only
ballast link disconnect <fingerprint>   # on the dashboard's machine: stop seeing that one only
```

No ballastd token goes to another machine. What a linked dashboard may do is the lesser of your
own token and the grant.

To switch linking off, set `links = false` under `[api]`.

What ballastd guarantees about security is in [SECURITY.md](../SECURITY.md).
