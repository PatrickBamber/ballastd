# 0005: Linked environments

Status: proposed for 0.5. Design only.

## One dashboard, independent machines

An environment is one daemon. Open the dashboard on any machine configured to aggregate
its peers. **All** shows a row per machine with its last successful refresh, access level,
memory pools, workloads and reservations. Tabs such as **DGX Spark**, *****REMOVED***** and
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

## Decision requested

Should 0.5 start with direct pairing, All and per-machine tabs, then add placement
recommendations once read-only aggregation and revocation have been tested?

Keep direct pairing usable without an account. A later paid service could offer device
discovery, team invitations and an encrypted relay for machines behind NAT. A relay
would still see connection metadata and incur bandwidth costs. Require local approval
of peer identities even after account sign-in. The service should have no daemon
control credentials, and a service outage should leave direct links usable.
