# 0007 Dashboard access and tray sign-in

Accepted for 0.4.1. Keep explicit bearer sign-in.

The tray opens a bare dashboard URL. The browser uses the token pasted in that
tab, which survives reloads in sessionStorage. It cannot see the tray's connection
settings. A successful login proves read access, so consult authenticated GET /about
for the actual scope. Validate a replacement there before discarding a working
session. Cancel pending confirmations and discard stale replies on a switch.
Clear the password field on submit and close. The server still checks every action.

## Alternative considered

A short-lived ticket in a link is itself a credential. Query strings can reach logs
and fragments remain visible to browser history or extensions. A bare URL alone
cannot identify which browser the operator intended to authorise. Never unlock
the next browser that connects. An HttpOnly cookie would also change the trust
boundary from one tab to every matching request, including other ports on the host.
The dashboard currently omits cookies and allows HTTP on private networks.

Revisit only with a protected transport and a browser-initiated pairing flow.
The browser would create a pending challenge, the trusted client would confirm
the matching machine, browser code and scope, and the daemon would atomically
consume it once within 30 seconds. Bind redemption to the requesting browser.
Issue a short-lived, host-only Secure HttpOnly SameSite=Strict session with
revocation, explicit logout, origin checks and CSRF protection. Require a dedicated
host and test replay, races, expiry, wrong origins and cross-tab behaviour before
enabling it. Keep all credentials out of URLs, logs and launch arguments.
