# 0010: Two-way links and introductions

Status: accepted December 2026, for 0.5.3. Extends [0008](0008-linked-environments.md).

## Problem

A link had one direction. The dashboard on one machine saw the others, and they saw only themselves.
To see everything from everywhere, every pair had to be paired by hand twice.

## Decision

A link stays one pinned, mutually authenticated TLS connection per direction, with a grant that the target
checks for every request. What is new is that an existing link can carry the *proposal* for others.

**The way back (offer).** Say A may see B. A's user chooses "let B see this machine too" and with which access,
by default the access that B gave A. A sends B, over the link they have, its listener's certificate, its addresses
and the access. B makes a new key and answers with its certificate. A stores that certificate as a grant. No code is
needed, as both ends of the connection are already pinned. The offer also carries a signature by A's listener key over
the key that A speaks with, so no machine can offer another one's identity, and pairing again retires A's older key. B accepts at once if A has control there; from a dashboard that may
only read, it is a proposal that B's user accepts. Accepting gives nobody access to B: B only learns where
A is.

An existing one-way link is upgraded in the same way, with one confirmation on the dashboard's side.
A daemon before 0.5.3 refuses the message, and the dashboard says that the other machine needs the update.

**The rest of the fleet (introduction).** A, linked both ways with B and C, can introduce them to each other. A's user
sees the pairs and confirms. A sends each of the two the other's name, addresses and certificate, and one random
code for both. Each side shows it as a proposal: "DGX Spark suggests linking Mac", with the fingerprint. **Nothing is trusted
until a user with control approves it on that machine**, and chooses the access there. Once both have, the one with the lower
fingerprint redeems the code at the other, and the way back follows as an offer.

A control grant thus never lets its holder decide who else gets in. That was the rule in 0008, and it stays.

## What it means for trust

- The introducer vouches: it names the certificates, so a compromised introducer could introduce a machine of its own
  under another name. It knows the code too, but redeeming it also takes a signature by the listener that was
  introduced. That is why each side approves locally, with a fingerprint to compare. The grant records who introduced it.
- An offer or introduction can only name addresses. A wrong address leads nowhere, as the certificate is pinned. At
  most eight addresses are kept per machine.
- An approved introduction can be redeemed once, within 24 hours. Only its hash is stored where it is redeemed.
- Proposals are bounded in number, expire, and are never followed further: who was introduced is not introduced on.

## Revocation

Either side can end a link at once and on its own. "Unlink" removes both directions here, then tells the other machine,
which removes what it holds about this one. If it cannot be told, its access is gone all the same, and its dashboard
says that it was revoked. The message carries a proof, signed with the listener key, so that the other machine also finds
a link that was paired by hand in each direction, where the two keys were never tied to each other. A machine before
0.5.3 cannot do that: ballast then says that access may remain, and which key to revoke.

Revoking one direction also cancels every offer that is still under way to that machine, so that an offer delivered late
cannot bring back what was taken away. An introduction that changes in machine, access, name or addresses is a new
proposal with a new id: an approval counts only for what was shown. Revoking an introducer shows which links came from it, and leaves the choice to the user.

## Several addresses

A machine may be reached over Tailscale and over the local network. A link keeps all addresses the other one named,
uses the first that answers, and keeps the others on standby. The dashboard says which is in use. HTTPS proxies and
relays such as T3 Connect cannot carry a link: mutual TLS has to end in ballastd itself. They are not shown as if they could.

## Preferences

*Prefer*, *normal*, *less often* and *manual only* belong to the dashboard's machine and are never sent. They order the
recommendations of `POST /placement`: running copies first, then the fewest stops, then the preference, then the most
memory left. *Manual only* is never recommended, but can be chosen. Nothing starts without a confirmation.
