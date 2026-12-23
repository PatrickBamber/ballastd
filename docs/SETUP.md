# Setting up ballastd

One machine, one daemon. The defaults work without editing anything: the daemon
listens only on this machine, needs no account, no root and no open port. Everything
about your network and security is your choice, and is made in two small files.

| File | What it holds |
| --- | --- |
| `~/.config/ballastd/ballastd.toml` | Memory pools, workloads, address and port. No secrets |
| `~/.config/ballastd/ballastd.env` | Bearer tokens, only if you want them (mode 0600) |

If `$XDG_CONFIG_HOME` is set, both are in `$XDG_CONFIG_HOME/ballastd` instead, also
wherever this guide says `~/.config/ballastd`. Keep them out of version control.

## 1. Install and start

You need Python 3.11 or later and [uv](https://docs.astral.sh/uv/) (or `pipx`, with
`pipx install` instead of `uv tool install`). ballastd is not on PyPI yet, so install
it from the repository:

```sh
uv tool install git+https://github.com/PatrickBamber/ballastd
config="${XDG_CONFIG_HOME:-$HOME/.config}/ballastd/ballastd.toml"
ballast init --detect -o "$config"
ballast doctor --config "$config"
```

`init --detect` only reads your hardware and writes a config that fits it. `doctor`
changes nothing and says what is missing, if anything.

Then start it:

| System | Command |
| --- | --- |
| Linux, macOS | `ballast service install` (add `--dry-run` to see what it would do) |
| Windows | `ballast serve --config "$HOME\.config\ballastd\ballastd.toml"` |
| Just trying it | Add `--fake` to `ballast serve`: nothing is ever launched |

On Windows write `"$HOME\.config\ballastd\ballastd.toml"` for `"$config"` in the first
commands, and use a Python from python.org or uv, not the Microsoft Store's.

Check it with `ballast status`, or open `http://127.0.0.1:7433/ui`.

## 2. Tell it what you run

Add each heavy program to `ballastd.toml`, with the most memory it needs:

```toml
[[workloads]]
name = "my-model"
charges = { host = "8GiB" }
[workloads.launch]
argv = ["/usr/bin/my-server", "--port", "8080"]
```

`charges` names the memory domains the program uses. They are the `[[topology.domains]]` in
your file, which `init --detect` wrote. `host`, the machine's own memory, is always there. A
GPU has one of its own, such as `gpu0` or `gpu1`: look up its `id` in your file, and for a
program that needs 8 GiB on it and 2 GiB of the machine's write
`charges = { gpu0 = "8GiB", host = "2GiB" }`.
Then run `ballast config check ~/.config/ballastd/ballastd.toml`, restart the daemon
(`ballast service install` again does that), and try `ballast plan my-model`: it says
what would happen without doing it.

## 3. Connect an agent

```sh
ballast mcp config --client claude-code --url http://127.0.0.1:7433 --no-token   # or codex, cursor, generic
```

This prints an entry to paste into the client. `--url` names the daemon on this machine, with
the `port` of your file: without it the entry is for whatever `BALLAST_URL` names, such as an
SSH tunnel to another machine. With `--no-token` it never sends a token that is meant for
another daemon. Plugins are described in [PLUGINS.md](PLUGINS.md).

If you set tokens (below), write `--token-env LOCAL_BALLASTD_TOKEN` instead of `--no-token`.
The entry then names that variable, but never contains the token. Set it where the agent
starts, for example in the shell you start it from:

```sh
export LOCAL_BALLASTD_TOKEN="$(sed -n 's/^BALLASTD_MUTATE_TOKEN=//p' \
  "${XDG_CONFIG_HOME:-$HOME/.config}/ballastd/ballastd.env")"
```

An agent that should only look needs no more than the `BALLASTD_READ_TOKEN`.

## 4. Choose who can reach it

| You want | Do this |
| --- | --- |
| Only this machine (default) | Nothing |
| Only this machine, but not every local program | Set tokens (below) |
| Your other machines, simplest | Leave the default and use an SSH tunnel (below) |
| Your other machines, directly | Tokens, and `host` under `[api]` (below) |

### Tokens

There are two scopes. `read` shows the state; `mutate` can also start, stop, reserve
and drain. On Linux and macOS:

```sh
(
  cd "${XDG_CONFIG_HOME:-$HOME/.config}/ballastd" &&
    see=$(openssl rand -hex 32) && change=$(openssl rand -hex 32) &&
    new=$(mktemp ./ballastd.env.XXXXXX) &&
    printf 'BALLASTD_READ_TOKEN=%s\nBALLASTD_MUTATE_TOKEN=%s\n' "$see" "$change" > "$new" &&
    [ ! -d ballastd.env ] && mv -f "$new" ballastd.env &&
    ballast service install --env-file "$PWD/ballastd.env"
)
```

Then check that `curl -i http://127.0.0.1:7433/status` answers `401`, and that `ballast
status` works in a new terminal, without settings for another machine. It takes the tokens
from that file by itself, so the daemon uses them, too.
On Windows, write the file into your user profile and start `ballast serve --env-file PATH`.

To replace a token, change the file and run `ballast service install` again, which keeps
using the file that was named last. Several tokens, separated by commas, are accepted for
each scope, so you can give each client its own and withdraw it.

### From another machine, through a tunnel

Nothing changes on the daemon's side. It works with any network you already have. On
your side use a port of its own, so that the server is not mistaken for a daemon on the
machine you sit at:

```sh
ssh -N -o ExitOnForwardFailure=yes -L 127.0.0.1:17433:127.0.0.1:7433 you@your-server
```

If that ends at once because the port is taken, pick another one. Do not go on without it,
or whatever has the port gets your token.

Then, in another terminal:

```sh
unset BALLAST_UDS BALLAST_TOKEN BALLASTD_TOKEN BALLASTD_READ_TOKEN BALLASTD_MUTATE_TOKEN
export BALLAST_URL=http://127.0.0.1:17433
export BALLASTD_TOKEN=<one of the tokens>   # only if the server has any
ballast status
```

`http://127.0.0.1:17433/ui` shows the server, too. With `BALLAST_URL` set, `ballast` never
sends the tokens in your own `ballastd.env`, and the first line makes it forget those of
another daemon that this terminal may know.
From now on commands in this terminal that ask a daemon, such as `ballast drain`, ask the
server. `ballast service`, `init` and `calibrate` are always about the machine you sit at.
Use another terminal for the daemon there.

This is also the way to use the web GUI remotely if the server has no tokens: it then
refuses changes from web pages that were not opened on a loopback address.

### From another machine, directly

1. Set tokens first. Without them the daemon refuses to start on any address but
   loopback.
2. In `ballastd.toml`, set the address to listen on. Prefer that of one interface, such
   as your VPN's, to `0.0.0.0`, which means all of them:

   ```toml
   [api]
   host = "<address of this machine>"
   port = 7433
   ```

3. Run `ballast service install` again, and allow the port in your firewall, only for
   the network that needs it. ballastd never changes firewall, VPN or SSH settings.
4. On the other machine:

   ```sh
   unset BALLAST_UDS BALLAST_TOKEN BALLASTD_TOKEN BALLASTD_READ_TOKEN BALLASTD_MUTATE_TOKEN
   export BALLAST_URL=http://<address or name>:7433
   export BALLASTD_TOKEN=<one of the tokens>
   ballast status
   ```

   Here, too, that terminal is for the server, except for `ballast service`.
5. Or open `http://<address or name>:7433/ui` in a browser there. With a control token (`mutate`)
   you can use all of it; with a read token you can look. If an action says
   "origin not allowed", there is a proxy in between that changes the `Host` header: add the
   address that your browser shows, without a path, and restart the daemon:

   ```toml
   [api]
   allowed_origins = ["https://ballast.example"]
   ```

For an agent on the other machine, give the server's token a name of its own:

```sh
ballast mcp config --client claude-code --transport streamable-http \
  --url http://<address or name>:7433 --token-env SERVER_BALLASTD_TOKEN
```

Set `SERVER_BALLASTD_TOKEN` in the environment the agent starts in. This entry connects
straight to the server and sends that variable only, never a `BALLASTD_TOKEN` which the
agent may have for a daemon on its own machine. Through a tunnel the address is
`http://127.0.0.1:17433`.

ballastd speaks plain HTTP, so a token can be read by whoever can read the traffic.
Use a network that encrypts (a VPN such as WireGuard), or put a reverse proxy with TLS
in front of the loopback address, with tokens set, and give clients its `https://` URL.
Do not expose the port to the internet.

## 5. Add a tray icon

Optional. `ballast tray` shows the daemon's state next to the clock, on this machine or for
the one that `BALLAST_URL` names. It needs a graphical session.

| Icon | Meaning |
| --- | --- |
| Green; on macOS white or black, like the other icons | Healthy |
| Amber | A memory pool has less than 10% headroom, or was not measured |
| Red | The daemon is down, not ready, or needs another token |

The menu lists each pool's headroom, also as a bar, the largest model loaded, the workloads and the leases.
Stop, evict and drain ask first. If idle workloads could be stopped to free memory, a line says so
and leads to the dashboard. "Open dashboard" opens `/ui`.

**Windows and macOS:** install the extra along with ballastd:

```sh
uv tool install "ballastd[tray] @ git+https://github.com/PatrickBamber/ballastd"
```

If you don't see it, the menu bar or taskbar may be hiding it: look behind the arrow, and drag the
icon out to keep it in view.

**Linux:** the icon needs PyGObject and AppIndicator, which come from the distribution, so
the tray gets an environment of its own that sees the system's Python packages (3.11 or
newer). On Debian and Ubuntu:

```sh
sudo apt install python3-venv python3-gi gir1.2-gtk-3.0 gir1.2-ayatanaappindicator3-0.1
python3 -m venv --system-site-packages ~/.local/share/ballast-tray
~/.local/share/ballast-tray/bin/pip install \
  "ballastd[tray] @ git+https://github.com/PatrickBamber/ballastd"
~/.local/share/ballast-tray/bin/ballast tray
```

**GNOME** shows no tray icons by itself. Ubuntu comes with the extension that adds them; on
other systems install
[AppIndicator Support](https://extensions.gnome.org/extension/615/appindicator-support/).
Without it `ballast tray` prints a warning, and the dashboard at `/ui` shows the same and more.

To start it at every login, for your user only, run this with the same `ballast`:

```sh
ballast tray autostart enable    # or disable, status
```

The entry holds no address and no token. The tray finds both as `ballast status` does, so set
`BALLAST_URL` and `BALLASTD_TOKEN`, if you need them, where your desktop session gets its
environment, not only in a terminal. On Windows these are your user's environment variables.
With only the read token the tray shows everything and may change nothing.

## 6. Change or remove it

- Address, port, pools, safety floors (`floor_bytes`), workloads and their limits are
  all in `ballastd.toml`. `ballast config check FILE` reports mistakes and unknown keys.
- `state_dir` is relative to the config file unless it is absolute.
- Upgrade: `uv tool upgrade ballastd`, then `ballast service install` with the same options
  as the first time (only the token file is remembered).
- Remove: `ballast tray autostart disable` if you use the tray, `ballast service uninstall --drain`, `uv tool uninstall ballastd`, and delete
  `~/.config/ballastd`.

What is and isn't supported on each system is in the [README](../README.md). What
ballastd guarantees about security is in [SECURITY.md](../SECURITY.md).
