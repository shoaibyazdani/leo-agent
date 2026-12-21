# Hermes dashboard compatibility (experimental)

LEO can speak the Hermes *dashboard* protocol, so clients built against a
Hermes dashboard can talk to LEO. This is a compatibility adapter, not
support for one app: dashboard clients speak REST + one WebSocket (password
login → session cookie → single-use WS ticket → JSON-RPC), and
`leo/interfaces/dashboard_compat.py` mirrors those wire shapes on the
outside while calling LEO's own turn engine, approvals and conversations
behind it. Conduit is the first client the shapes were tested against
(fake-client tests; no device yet), and Hermex-shaped protocol tests sit
alongside. Client-specific quirks are isolated and labelled in the code;
the core adapter stays protocol-shaped.

**A dashboard-compat sign-in is full operator authority** — chat is tool
execution is approvals. Treat the compat password like `LEO_API_TOKEN`.

## Compatibility matrix

Expected to work through the dashboard protocol (password sign-in against
a dashboard address). "Expected" is honest wording: only fake-client
protocol tests exist so far, no real client has been run against LEO yet.

| Client | Via this adapter | Notes |
| --- | --- | --- |
| Conduit | Expected | First client tested against (fake-client shapes). |
| Hermex | Expected | Handshake shapes read from its public repo and pinned in tests (`auth_required` discovery, `client.capabilities` first frame, string-id `gateway.ping`, `/api/auth/me`, `/api/profiles/active`). Not run on a device. |
| Herald | Expected | Dashboard-protocol client; untested. |
| Companion | Expected | Dashboard-protocol client; untested. |
| Moonstone | Expected | Dashboard-protocol client; untested. |
| HQ (Nous sign-in) | **No** | Hosted Nous account sign-in is not the dashboard password protocol; this adapter offers no browser/OAuth flow (`auth_flows` is empty). |
| Flutter Conduit (API-server mode) | **No** | API-server mode is a different protocol surface; only dashboard mode applies. |

Push notifications, Live Activities and Watch calls do **not** come with
dashboard compatibility: each client needs its own relay/plugin on the
host (its developer's APNs relay), which an adapter cannot mint for an app
it does not own. Approvals still arrive via Telegram/WhatsApp.

## Enable it

Experimental and off by default. Every compat route answers 404 until you
enable it *and* set credentials. In `leo.yaml`:

```yaml
dashboard_compat:
  enabled: true
  username: shoaib
```

and in the service environment (never in the config file):

```sh
LEO_DASHBOARD_COMPAT_PASSWORD='<a long random password>'
# Recommended, so device sessions survive a LEO restart:
LEO_DASHBOARD_COMPAT_SESSION_SECRET='<another long random value>'
```

Or purely from the environment, no config edit:

```sh
LEO_DASHBOARD_COMPAT_ENABLED=1
LEO_DASHBOARD_COMPAT_USERNAME=shoaib
LEO_DASHBOARD_COMPAT_PASSWORD='<a long random password>'
```

Optional: `LEO_DASHBOARD_COMPAT_SESSION_TOKEN='<token>'` enables the
Hermes session-token sign-in mode (`X-Hermes-Session-Token`) as a fallback.
`dashboard_compat.session_ttl_seconds` bounds a device sign-in (default 30
days). Restart LEO after changing these.

The first draft's names still work as aliases: the `conduit_bridge` config
key and the `LEO_CONDUIT_BRIDGE_ENABLED` / `LEO_CONDUIT_USERNAME` /
`LEO_CONDUIT_PASSWORD` / `LEO_CONDUIT_SESSION_SECRET` /
`LEO_CONDUIT_SESSION_TOKEN` environment variables. The dashboard-compat
names win when both are set.

Recommended alongside: `security.wait_for_approval: true` in `leo.yaml`, so
a turn that raises an approval card waits for your tap in the client and
then continues the same tool call instead of ending the turn.

## Expose it — Tailscale only

Do **not** put this on the public internet. Keep LEO bound to loopback and
publish it to your tailnet only, e.g.:

```sh
tailscale serve --bg http://127.0.0.1:8765
```

Then in the client, add a dashboard with the Tailscale address, for example
`https://<your-machine>.<your-tailnet>.ts.net` (or the `100.x` Tailscale IP
with the port, `http://100.x.y.z:8765`), and sign in with the compat
username/password above. The bot/profile list shows **LEO** (plus LEO's
specialists as cosmetic bots whose chats still run as LEO); existing LEO
conversations appear in the chat list.

## Security notes

- Login guessing is bounded at evaluation, not just in the response:
  once failures pile up (10 failures/minute per client+username cap, plus
  a global failure cap), a progressive delay — capped at 2 seconds — is
  slept *before* the credential is checked, and only two evaluations run
  at once with a small bounded queue behind them (further attempts are
  refused 429 unevaluated). Parallel guesses therefore queue behind the
  delay instead of parallelising it away. The failure caps alone never
  lock a correct login out — it is delayed by at most that cap plus the
  bounded queue — so someone who can reach the login route cannot lock
  you out just by failing (behind Tailscale Serve, every client shares
  one source address). The one exception is a sustained flood that
  keeps the bounded evaluation queue full: while it lasts, your own
  attempt can also be refused 429 unevaluated, until the queue drains.
  Every sign-in, failure, logout and approval resolution is written to
  the audit log;
  passwords/secrets are never logged.
- Each sign-in is a device session, stored hashed, behind a signed HttpOnly
  cookie, bound to the password it signed in with. WebSocket tickets are
  single-use, expire in ~30 seconds, and stay bound to that device session:
  a ticket minted just before a revocation or password rotation cannot
  connect afterwards. Note the ticket travels in the WebSocket URL query
  string (the Hermes dashboard protocol mandates it), so it can land in
  uvicorn or proxy access logs; single-use plus the ~30-second expiry bound
  that exposure, and a used or expired ticket is worthless.
- Lost phone: sign in from another device and call
  `POST /api/auth/sessions/revoke-all` (with your cookie). Revocation cuts
  live access, not just the next sign-in: established sockets are closed
  (their turns cancelled), outstanding tickets are refused, and a
  revocation epoch invalidates every principal minted before it. It also
  cuts session-token mode: the current `LEO_DASHBOARD_COMPAT_SESSION_TOKEN`
  stops authenticating entirely (new connections included) until you
  rotate it — a fresh password sign-in still works. Logout does the same
  for that one device; for a session-token client (identified by
  user-agent + source host, so token clients no longer share one device
  id) logout cuts that device until the token is rotated, leaving other
  token devices and cookie sessions alone. Rotating
  `LEO_DASHBOARD_COMPAT_PASSWORD` (or the session token / signing secret)
  likewise invalidates device sessions and live sockets on their next
  request; disabling the adapter does too, and a mid-turn watchdog
  notices within a couple of seconds even during a silent tool call.
  `GET /api/auth/sessions` lists signed-in devices.
- `GET /api/status` answers unauthenticated for discovery, but only with
  the gateway shape (`auth_required`, sign-in providers): model and version
  are shown only to an authenticated compat session.
- Approvals resolve through LEO's existing digest-bound card path: the
  adapter records the exact card it showed (full task text in the card
  description), to which device, and refuses to resolve a card that changed
  since, one it never presented to that device, or a presentation older
  than 15 minutes (reopen the chat to re-present it). Command cards offer
  only approve-once/deny through the adapter — no session/always grant is
  minted here, so none is advertised. Schedule cards keep their
  session/always choices, labelled with their real scope in the card text,
  and those choices forward to LEO's existing schedule-grant logic.
  Approval policy (yolo / approvals.mode) cannot be changed through the
  adapter.
- Busy mode (`config.set busy`) is honoured when a prompt arrives during a
  running turn: `steer` injects a correction at the turn's next model
  boundary, `queue` parks a durable follow-up, `interrupt` stops the
  running turn and runs the new prompt. Unknown values are refused.
- The adapter does not weaken existing auth: `LEO_API_TOKEN` still guards
  every non-compat route exactly as before. Compat path exemption matches
  exact paths or slash-boundary prefixes only, so sibling paths such as
  `/api/profilesXYZ` keep token auth.

## What works and what does not

Works (protocol level, fake-client tested): discovery, sign-in, identity
and active-profile probes, bot/profile list, session
list/open/create/rename/archive/delete, chat streaming (deltas, reasoning,
tool cards, status), stop/steer, approval + clarify + secret cards, slash
command catalog + `slash.exec`, image/file attachments staged into the next
prompt, model list (read-only), reconnect + resume (transcript + pending
approvals replay).

Does not (deferred, by design or by physics):

- **No push notifications, Live Activities or Watch calls** (see the matrix
  caveat above).
- Kanban, cron UI, skills toggles, model switching, voice, rooms/groups and
  rich cards are not mapped yet; those tabs will be empty or error, and
  unknown RPCs answer `-32601` so clients degrade instead of hanging.
- Disconnecting mid-turn cancels the turn (the transcript still lands in
  history); stream detach/reattach is a later phase.
- Specialist bots are cosmetic: each has its own Bot Chat conversation, but
  replies are LEO's.

Protocol drift is expected over time: dashboard clients track Hermes
releases. The fake-client tests (`tests/test_dashboard_compat.py`) pin the
shapes LEO speaks; re-check on a real device after client updates, and
treat each client's first real connection as unverified until then.
