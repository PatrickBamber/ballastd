# Order waiting work

How to choose who goes first when several agents or scripts want the same memory. What each setting means
exactly: [Queue order](REFERENCE.md#queue-order) in the reference.

## 1. Let work wait

Only a request that waits has a place in the queue:

```sh
ballast reserve --wait 60 12GiB -- ./render.sh
ballast run --wait 60 chat -- ./ask.sh
```

Over MCP, give `wait_s` to `reserve_memory` or `acquire_lease`.

## 2. Choose a policy

| You want | Policy | Also give |
| --- | --- | --- |
| The most work done, whatever the order | `first_fit` | |
| Whoever came first | `fifo` | |
| Important work first | `priority` | `ballast reserve --priority 5`, or `priority` in `[policies.NAME]` for a profile |
| Quick jobs not stuck behind long ones | `shortest` | `--estimate 90` on `reserve`, `run` or `lease acquire` |
| No agent that takes everything | `fair_share` | `ballast reserve --thread ID`, if ballastd does not find the thread itself; a lease uses `owner` |
| Nobody who gives up | `deadline` | |

```sh
ballast advanced set queue_policy=priority
```

In the dashboard it is under **Settings > Advanced**. An agent can do the same with the MCP tool `set_advanced_settings`, and `[advanced]` in `ballastd.toml` holds what counts
from the start. A change applies at once, also to those that wait already.

## 3. Look at it

```sh
ballast queue            # this machine
ballast queue --fleet    # with the linked machines
```

## 4. Adjust it

- Small work waits although there is room for it: `ballast advanced set queue_backfill=on`.
- Low priorities still go first now and then: they have waited for `queue_ageing_s`. Raise it, or set it to 0 if they may
  wait until they give up.
- Back to the default: `ballast advanced reset queue_policy queue_ageing_s queue_backfill`.

## bcoord

`bcoord run --mem 8G` waits by itself. It uses the policy of ballastd, or its own:

```sh
bcoord config set queue.policy shortest
bcoord run --mem 8G --estimate 60 -- pytest -q
```
