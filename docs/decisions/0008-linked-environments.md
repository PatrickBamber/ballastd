# 0008: Linked environments

Status: accepted December 2026, with placement recommendations from the start. Pairing in the dashboard since 0.5.2.

## One dashboard, independent machines

An environment is one daemon. Open the dashboard on any machine configured to aggregate
its peers. **All** shows a row per machine with its last successful refresh, access level,
memory pools, workloads and reservations. Tabs such as **DGX Spark**, **Gaming PC** and
**Mac** open the usual single-machine controls. The local tab works even if every peer is down.

Every card, drawer and confirmation names the machine. For example, a confirmation says
“Stop chat on DGX Spark?” Two machines can both run `chat`. Identify a running instance
by the paired daemon's stable identity and its workload ID. Keep both fixed as the user
switches tabs or renames a machine. Show a short identity alongside duplicate names.
If a peer stops answering, mark its figures stale and disable its controls. Never render
missing figures as zero or add free memory across machines to decide what fits.

## Where to aggregate

| Option | Benefit | Cost |
| --- | --- | --- |
| Browser contacts each daemon | No intermediary | Every browser needs peer credentials and cross-origin access to every machine |
| One daemon queries explicitly paired peers | One browser origin and one place to revoke a dashboard's access | That daemon must be reachable and trusted with its grants |
| Hosted coordinator | Easier discovery across networks | Account, availability and privacy costs even for people on one network |

Start with the second option. Poll each peer independently with a deadline and a limit on
concurrent requests. Ask only for its local state. An A–B link and a B–C link give A no
access to C. A peer that lacks support for linking stays separate.

## Pairing and revocation

1. An administrator on the target enables pairing briefly. Show a single-use invitation
   and the target's identity fingerprint locally. Exchange the invitation out of band.
   Keep it out of URLs, history and logs.
2. On the dashboard machine, an administrator enters the target's address and verifies
   its fingerprint. Use mutually authenticated TLS with a distinct client key per link.
   The target operator confirms the requesting identity and grants read access by default.
   Control requires explicit approval on the target. Pairing in reverse is separate.
3. Store private keys with service-only access. Each target checks the grant on every
   request. The dashboard also checks the signed-in user's scope. A read-only user
   cannot use a control grant. No root token or browser token crosses the link.
4. Either end can disconnect. Revocation on the target invalidates the grant even on
   existing connections. A changed key requires fresh approval. Audit the peer, action,
   target IDs and result without credentials.

Only the operator can configure destinations. Browser requests name a paired identity
and a supported operation. Never accept arbitrary proxy URLs, redirects or forwarded
authorization headers. A compromised dashboard machine can exercise all its grants,
so pair only the machines needed and limit control to trusted dashboards.

## Choosing where to run a workload

Start with a recommendation for each new launch. Match profiles explicitly declared
equivalent by their operators. The same name alone says nothing about model version,
available data or whether the client can reach the model. Respect location restrictions
before asking eligible, reachable daemons for plans.

Prefer a compatible running instance that can be reused, then a plan without eviction.
Show each candidate's limiting pool, remaining headroom and proposed victims. For
example, if the Spark would have to evict speech recognition and the Mac can start
chat without eviction, recommend the Mac. The user chooses and confirms one target.

Only that daemon can admit the workload, issue and renew its lease, evict approved
victims or verify release. Recheck the plan there at admission. If the victims change,
ask again. If the reply is lost, show the outcome as unknown and reconcile with the
same daemon before retrying. Never start a second copy elsewhere on timeout.
Keep Drain and Optimise per machine. Defer automatic placement, migration of live
workloads and routing individual model requests.

## How it is built

| Part | Choice | Instead of |
| --- | --- | --- |
| Transport | One length-prefixed JSON message each way per TLS 1.3 connection, from the standard library | A second HTTP server and client, with redirects, proxies and headers to forbid |
| Keys and certificates | `cryptography`, only with the extra `ballastd[links]` | Running `openssl`, or a dependency for everybody |
| Trust | Pinned SHA-256 fingerprints of self-signed certificates, a new key per link | A private certificate authority, which one leaked key would open completely |
| State | `links.json` and one key file per link in `links_dir`, written atomically under a lock | The state database, which the daemon holds while the command has to change it |
| Pairing | The dashboard or the command line, on either machine | The command line only, as in 0.5.0: nobody found it |

An invitation is one line of text that holds the address, the target's fingerprint, a single-use code and the
name, so that nobody types a fingerprint. Whoever has it can ask for access within five minutes, but not get in:
the target's user compares the dashboard's fingerprint and approves it, in the dashboard, the tray or on the
command line. The browser shows the invitation once and keeps it nowhere. It is never part of an address or a log
line. Approving, inviting and connecting need full control of the machine they happen on, and none of them
crosses a link.

Links are kept next to the configuration unless `links_dir` says otherwise, and `links = false` switches them
off. Nothing listens before a machine is shared for the first time.

A machine that does not answer is told apart by what went wrong: the port refuses (ballastd is not running),
nothing answers (unreachable), nothing answers although that machine asked here within five minutes and after the first failure
(as with an access rule of a VPN that blocks one direction), too slow, not approved yet, approval revoked, or another identity. The dashboard
says so in words, with what to do.

In the dashboard, inviting and approving need a configured token. Without one every local program has the API and
could open the machine to others. `ballast link` works without, as it needs the user's own files.

The listener is an exception to the rule that ballastd never listens beyond loopback without bearer tokens:
its mutual TLS takes their place. The dashboard forwards only the operations in `link_scope.py`, which the
target checks again, together with its grant. Neither side forwards on to a third machine.

A start through a link may take as long as the model needs to load, so changes have a long limit and never
hold up the figures. Each linked machine has its own limit on calls under way: one that hangs delays no other,
and a change over the limit is refused, never queued, as it could otherwise run long after the user gave up.
Stopping the dashboard's daemon ends the calls it has open. If the answer is lost, the dashboard says that the outcome is unknown and does not
try again.

The recommendation prefers, in this order: a copy that runs already, a start that stops nothing, the fewest
stops, and the most memory left in the tightest pool. It compares dry runs, and changes nothing. A running
copy counts only if it was started with the current configuration. Only machines known to allow control are
asked. A new grant is known after the next answer of any kind from that machine, which an open dashboard gets
within seconds; a script that only calls `POST /placement` has to read something from it first.

## Later

Automatic placement, moving live workloads and routing single requests stay out. Direct links have to work
without an account. A paid service could later offer discovery, team invitations and an encrypted relay for
machines behind NAT. It would see connection metadata, so machines would still approve each other's
fingerprints locally, and it would never hold a credential that controls a daemon.
