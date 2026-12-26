# 0016: Sensible defaults up front, enthusiast settings under Advanced

Status: accepted, December 2026.

## Context

`ballastd` has thresholds and policy switches that most users never need to touch — such as
when Auto Optimise triggers, how long it pauses between stops, which environment variables
identify a reservation's caller, and how much Windows commit space admissions leave free.
Exposing every knob on the main screen clutters day-to-day operation, while hard-coding them
as constants blocks enthusiasts and operators on unusual hardware. Editing `ballastd.toml` by
hand also requires a daemon restart and risks breaking user formatting or comments if the
daemon writes back to the config file.

This decision builds on [0004](0004-optimise.md), [0012](0012-adaptive-auto-optimise.md)
(which rejected adaptive self-tuning in favour of fixed, user-tunable settings), and
[0013](0013-owner-identity.md).

## Decision

**Keep sensible defaults up front, and group tunable runtime settings under Advanced using
one shared `Book` abstraction (`src/ballastd/autosettings.py`).**

Three settings books currently use this mechanism:

| Book | Config section | Runtime override file | Surfaces |
| --- | --- | --- | --- |
| Auto Optimise | `[auto_optimise]` | `<state_dir>/auto-optimise.json` | Web UI (**Workloads > Advanced**), CLI (`ballast auto`), HTTP API (`/optimise/settings`), MCP (`get_auto_optimise_settings` / `set_auto_optimise_settings`), `ballastd.toml` |
| Ownership | `[ownership]` | `<state_dir>/ownership.json` | Web UI (**Reservations > Advanced: who a reservation is for**), CLI (`ballast ownership`), HTTP API (`/ownership`), MCP (`get_ownership_settings` / `set_ownership_settings`), `ballastd.toml` |
| Advanced (Windows commit guard, macOS guard, crash log) | `[advanced]` | `<state_dir>/advanced.json` | Web UI (**Memory guard settings > Advanced**), CLI (`ballast advanced`), HTTP API (`/settings/advanced`), MCP (`get_advanced_settings` / `set_advanced_settings`), `ballastd.toml` |

Design rules enforced by `Book` and `Setting`:

1. **Single source of truth for names, ranges, defaults, and help text.** Numeric/switch
   settings are declared once in `SETTINGS` (`autosettings.py`, `advancedsettings.py`) and
   strict Pydantic models (`AutoSettings`, `OwnershipSettings`, `AdvancedSettings`). CLI,
   HTTP API, MCP schemas, and UI all validate against the same definitions.
2. **Three-tier precedence: `saved > config > default`.** Every read reports each setting's
   effective value and its `source` (`"saved"`, `"config"`, or `"default"`).
3. **Never rewrite `ballastd.toml`.** Runtime changes made via UI, CLI, HTTP API, or MCP are
   written atomically (`mkstemp` + `fsync` + `replace`) to `<state_dir>/*.json` before taking
   effect in memory, so changes apply immediately and survive restarts without touching the
   user's hand-edited config file.
4. **Explicit reset via `null`.** Sending `null` for a field (or running `ballast <group> reset`)
   removes the runtime override so the setting falls back to `ballastd.toml` or the default.
   When no overrides remain, the JSON file is removed.
5. **Fail-safe on corrupt override file.** If `<state_dir>/*.json` is unreadable or fails
   validation at startup, the daemon still starts using `ballastd.toml` / defaults and
   surfaces a `problem` message across all surfaces; the next valid save replaces it.
6. **Operational safety switches are not persisted settings.** Auto Optimise's active `mode`
   (`off`, `balanced`, `aggressive`) is intentionally excluded from `AutoSettings`: it always
   starts `off` after a daemon restart and has no MCP mutation tool.

## Alternatives considered

- **Edit `ballastd.toml` in place from the daemon.** Would require a format-preserving TOML
  writer and write permissions on the config directory (which may be read-only under a system
  service), and risks corrupting user comments. (By contrast, `bcoord` has no daemon and edits
  its own small `config.toml` via text replacement under a lock; see [0011](0011-coord-add-on.md).)
- **Config-file-only settings (restart required).** Forces operators to restart `ballastd`
  to adjust a threshold. On Windows, restarting the daemon also ends running workloads, making
  restart-only tuning disruptive.
- **Database table inside SQLite.** Mixing user preferences with the fail-closed admission
  state store would complicate crash recovery and prevent simple inspection or manual removal
  of a single JSON override file.
- **Adaptive self-tuning instead of exposed knobs.** Evaluated and rejected in
  [0012](0012-adaptive-auto-optimise.md) because fixed tuned settings outperformed both the
  feedback controller and the learner.

## Consequences

- **Consistent experience across every interface:** a user or automation tool can inspect
  and adjust the same settings from CLI, config, HTTP API, MCP, or (for Auto Optimise and
  Ownership) the collapsed Advanced sections of the Web UI.
- **Zero-restart tuning:** changes take effect immediately (and for Auto Optimise, safely
  clear the current pressure streak and end any pass in progress).
- **Two places to look if debugging precedence:** an operator who edits `ballastd.toml` must
  remember that a prior runtime override in `<state_dir>/*.json` takes precedence until reset.
  Every `show` command and API response mitigates this by displaying each setting's `source`.
- **UI gap to track:** `[advanced]` (`commit_guard`, `commit_floor_bytes`) is implemented on
  CLI, config, HTTP API, and MCP, and is not yet rendered as a Web UI panel.
