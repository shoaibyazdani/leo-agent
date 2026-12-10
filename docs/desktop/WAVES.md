# LEO Agent Desktop — Build Log

The build ran in waves: parallel owner agents on disjoint files, each wave
followed by a review round (reviewer → fixes → re-review) before the next.

## Wave 1 — foundation

Owners: design tokens + glass, components + icons, platform library + shell +
route. The router is mounted at `/desktop` from the API composition root.

Review round 1: NO-GO. Fixed: relative asset URLs resolving to the legacy
dashboard mount; the ambient background colliding with the `.field` form
class; transition-list tokens substituted into `animation` shorthands (motion
silently dead); prose not escaped before inline markdown (raw `<script>` could
reach innerHTML); `onDone` never firing on stream errors; a view mount error
masked as "Coming soon"; light badge contrast; non-local URLs accepted.

## Wave 2-3 — views

Owners (one per view pair): chat; tasks + approvals; agents + skills; memory +
models; tools; integrations; events; settings. Each owns only its module and
stylesheet.

Review round 1: NO-GO. Fixed: approval buttons left disabled after a failed
decision (approvals, chat); chat schedule cards reading choices/digest from the
raw row instead of the card projection, and skipping the presentation ack;
batched allows omitting `include`; events paging repeating or losing pages
(exclusive keyset cursors need a client-side stack); integrations labelling an
unconfigured channel "Enabled"; models reading a provider catalog the usage
endpoint never sends.

Review round 2: NO-GO on one major (the cursor stack was seeded with the first
page's null cursor) plus FIX-NOW items. Fixed: cursor seeding and pager
visibility; mismatch verification reading as Degraded; the enable sheet's
focus trap, focus restore and teardown; a double render in approvals; a
shadowed variable and a repeated ack in chat; a pending skill approval shown
as a failure; a malformed JSDoc.

Review round 3: **GO**. One low-severity teardown race was fixed as a
follow-up (the enable sheet must not open after teardown).

## Deferred (documented, non-blocking)

`el()` / `detailText` / `humanize` are duplicated per view; the live event
list has no client dedupe (the server stream already dedupes per connection);
tasks/approvals rely on sequence guards rather than AbortController; two views
inject CSS differently; the models `lastSeen` compare is lexical (correct for
the API's uniform UTC ISO timestamps).

## Verification

- `tests/test_desktop_renderer.py` (static contract, routing, escaping, SSE,
  URL refusal) and the existing shell/IPC tests pass.
- The shell was driven in real Chrome against a live LEO backend: it boots and
  renders with no page errors.
- The packaging config validates for macOS (dmg/zip), Windows (nsis/portable)
  and Linux (AppImage/deb); installers were not built here (electron-builder is
  not installed in this environment).
