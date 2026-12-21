# Conduit bridge — use the Hermes Conduit app with LEO

The bridge lets the stock Hermes Conduit iOS app talk to LEO. Conduit speaks
to a Hermes *dashboard* (REST + one WebSocket, password login → session cookie
→ single-use WS ticket); LEO impersonates that shape in
`leo/interfaces/conduit_bridge.py` and calls its own turn engine, approvals
and conversations behind it. No Conduit changes, no fork.

**A bridge sign-in is full operator authority** — chat is tool execution is
approvals. Treat the bridge password like `LEO_API_TOKEN`.

## Enable it

Off by default. Every bridge route answers 404 until you enable it *and* set
credentials. In `leo.yaml`:

```yaml
conduit_bridge:
  enabled: true
  username: shoaib
```

and in the service environment (never in the config file):

```sh
LEO_CONDUIT_PASSWORD='<a long random password>'
# Recommended, so device sessions survive a LEO restart:
LEO_CONDUIT_SESSION_SECRET='<another long random value>'
```

Or purely from the environment, no config edit:

```sh
LEO_CONDUIT_BRIDGE_ENABLED=1
LEO_CONDUIT_USERNAME=shoaib
LEO_CONDUIT_PASSWORD='<a long random password>'
```

Optional: `LEO_CONDUIT_SESSION_TOKEN='<token>'` enables Conduit's
session-token sign-in mode (`X-Hermes-Session-Token`) as a fallback.
`conduit_bridge.session_ttl_seconds` bounds a device sign-in (default 30
days). Restart LEO after changing these.

Recommended alongside: `security.wait_for_approval: true` in `leo.yaml`, so a
turn that raises an approval card waits for your tap in Conduit and then
continues the same tool call instead of ending the turn.

## Expose it — Tailscale only

Do **not** put this on the public internet. Keep LEO bound to loopback and
publish it to your tailnet only, e.g.:

```sh
tailscale serve --bg http://127.0.0.1:8765
```

Then in Conduit, add a dashboard with the Tailscale address, for example
`https://<your-machine>.<your-tailnet>.ts.net` (or the `100.x` Tailscale IP
with the port, `http://100.x.y.z:8765`), and sign in with the bridge
username/password above. The bot list shows **LEO** (plus LEO's specialists
as cosmetic bots whose chats still run as LEO); existing LEO conversations
appear in the chat list.

## Security notes

- Login is rate-limited (10 attempts/minute per client+username, plus a
  global failure cap) and every sign-in, failure, logout and approval
  resolution is written to the audit log. Passwords/secrets are never logged.
- Each sign-in is a device session, stored hashed, behind a signed HttpOnly
  cookie. WebSocket tickets are single-use and expire in ~30 seconds.
- Lost phone: sign in from another device and call
  `POST /api/auth/sessions/revoke-all` (with your cookie), or rotate
  `LEO_CONDUIT_PASSWORD` + `LEO_CONDUIT_SESSION_SECRET` and restart.
  `GET /api/auth/sessions` lists signed-in devices.
- Approvals in Conduit resolve through LEO's existing digest-bound card
  path: the bridge records the exact card it showed (full task text in the
  card description) and refuses to resolve a card that changed since, or one
  it never presented. Approval policy (yolo / approvals.mode) cannot be
  changed through the bridge.
- The bridge does not weaken existing auth: `LEO_API_TOKEN` still guards
  every non-bridge route exactly as before.

## What works (MVP) and what does not

Works: sign-in, bot list, session list/open/create/rename/archive/delete,
chat streaming (deltas, reasoning, tool cards, status), stop/steer,
approval + clarify + secret cards, slash command catalog + `slash.exec`,
image/file attachments staged into the next prompt, model list (read-only),
reconnect + resume (transcript + pending approvals replay).

Does not (deferred, by design or by physics):

- **No push notifications, Live Activities or Watch calls.** Those need the
  Conduit notifier plugin and the Conduit developer's APNs relay; a bridge
  cannot mint Apple push for an app it does not own. Approvals still arrive
  via Telegram/WhatsApp.
- Kanban, cron UI, skills toggles, model switching, voice, rooms/groups and
  rich cards are not mapped yet; those tabs will be empty or error, and
  unknown RPCs answer `-32601` so the app degrades instead of hanging.
- Disconnecting mid-turn cancels the turn (the transcript still lands in
  history); stream detach/reattach is a later phase.
- Specialist bots are cosmetic in the MVP: each has its own Bot Chat
  conversation, but replies are LEO's.

Protocol drift is expected over time: Conduit tracks Hermes releases. The
fake-Conduit integration test (`tests/test_conduit_bridge.py`) pins the
shapes LEO speaks; re-check on-device after Conduit updates.
