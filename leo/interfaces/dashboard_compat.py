"""Hermes dashboard protocol compatibility (experimental, issue #406).

This is not support for one app. It is a compatibility adapter: LEO speaks
the Hermes *dashboard* protocol on the outside — REST under ``/api/...``
plus one WebSocket at ``/api/ws`` carrying JSON-RPC 2.0, authenticated by
password login -> session cookie -> single-use WS ticket — and calls LEO's
existing services on the inside. Any client built against a Hermes
dashboard is expected to work through it; Conduit is simply the first
client the shapes were tested against (fake-client tests, no device yet),
with Hermex-shaped protocol tests alongside. Client-specific quirks are
isolated and labelled where they occur; the core adapter stays
protocol-shaped. No client code is copied; only wire shapes are mirrored.

Security posture (a dashboard-compat sign-in is full operator authority:
chat is tool execution is approvals):

- OFF BY DEFAULT. Every compat route answers 404 until the operator sets
  ``dashboard_compat.enabled`` (or ``LEO_DASHBOARD_COMPAT_ENABLED=1``) AND a
  username AND a password (read only from the environment variable named by
  ``dashboard_compat.password_env``, default ``LEO_DASHBOARD_COMPAT_PASSWORD``).
- The adapter has its OWN auth. ``api.py`` exempts exactly the compat paths
  (exact paths or slash-boundary prefixes, see ``is_dashboard_compat_path``) from the
  ``LEO_API_TOKEN`` middleware; nothing else changes, and a disabled adapter
  is a 404, never an open door.
- Password login evaluation is bounded: once failures pile up a
  progressive delay is slept *before* the credential is checked, and only
  a small number of evaluations run (or queue) at once, so parallel
  guessing cannot parallelise the delay away. The failure caps alone
  never lock a correct credential out (it is delayed by at most that
  cap plus the bounded queue); only a sustained flood that keeps the
  evaluation queue full can also get the owner a 429 until it drains.
  Sessions are device-scoped, revocable
  rows (hashed at rest) behind a signed HttpOnly cookie; WS tickets are
  single-use, live ~30 seconds, and stay bound to the device session and
  credential fingerprint they were minted under. Revoking sessions, logging
  out, disabling the adapter, rotating the password/session token, or session
  expiry cuts live sockets too: connections are closed from a registry and
  every RPC revalidates the principal.
- Approvals resolve through the existing digest-bound
  ``approval_actions.resolve_approval_decision``. The adapter records the
  exact card (digest/action/choices) it presented, to which device, and
  refuses to resolve against a card that changed since, one it never
  presented to that device, or a presentation older than its TTL. Command
  cards offer only once/deny through the adapter; schedule cards keep their
  session/always choices, labelled with their real scope and forwarded to
  the existing schedule-grant logic.
- Expose only over Tailscale / a private network. See
  ``docs/DASHBOARD_COMPAT.md``.

Known limits (deferred, not faked): no push / Live Activities (each client
needs its own relay/plugin on the host), no kanban/cron/skills/model
switching UI surfaces, no stream detach/reattach (disconnect cancels the
turn; the transcript still lands in history), specialist bots are cosmetic
chats that run as LEO.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Awaitable, Callable

from fastapi import APIRouter, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import JSONResponse

from .. import db
from ..contracts import TurnContext, new_id, surface_capabilities, utcnow
from ..tools.conversation_tools import redact_preview_content

_LOG = logging.getLogger(__name__)

router = APIRouter(tags=["dashboard-compat"])

#: Paths ``api.py`` exempts from the LEO_API_TOKEN middleware. The adapter
#: router owns them and enforces its own auth (or 404s while disabled).
#: Exact paths match only themselves and prefixes require the trailing
#: slash, so a sibling like ``/api/profilesXYZ`` is never exempt: a future
#: non-adapter route under a similar name keeps token auth.
DASHBOARD_COMPAT_EXACT_PATHS = frozenset({
    "/auth/password-login",
    "/api/status",
    "/api/profiles",
    "/api/ws",
})
DASHBOARD_COMPAT_PATH_PREFIXES = (
    "/api/auth/",
    "/api/profiles/",
    "/api/sessions/",
)


def is_dashboard_compat_path(path: str) -> bool:
    """True only for a adapter-owned path, with a real path boundary."""
    return path in DASHBOARD_COMPAT_EXACT_PATHS or path.startswith(DASHBOARD_COMPAT_PATH_PREFIXES)


COOKIE_NAME = "leo_dashboard_compat_session"
WS_TICKET_TTL_SECONDS = 30.0
MAX_WS_TICKETS = 256
LOGIN_RATE_LIMIT = 10          # failures per window, per client+username
LOGIN_RATE_WINDOW_SECONDS = 60.0
LOGIN_GLOBAL_RATE_LIMIT = 30   # failures per window across all clients
# Progressive delay before a login credential is *evaluated*, once
# failures pile up. It is slept inside the evaluation gate below, so it
# bounds the guessing rate itself (parallel guesses queue behind it)
# instead of merely delaying failure responses. A correct login waits at
# most LOGIN_DELAY_MAX_SECONDS plus a bounded queue; it is never locked
# out by the failure caps.
LOGIN_DELAY_AFTER_FAILURES = 8
LOGIN_DELAY_BASE_SECONDS = 0.05
LOGIN_DELAY_MAX_SECONDS = 2.0
# Concurrent credential evaluations, and how many further attempts may
# queue for a slot. Past that, attempts are refused 429 *unevaluated*:
# the queue itself must not become an unbounded guessing backlog (or a
# way to make the owner wait behind an arbitrary number of guesses).
LOGIN_MAX_CONCURRENT_EVALUATIONS = 2
LOGIN_MAX_QUEUED_EVALUATIONS = 8
# Mid-turn authority watchdog: config-side cuts (disable, rotation,
# expiry) are noticed within this interval even during a long silent
# tool call, not only when the next stream event arrives.
TURN_AUTH_WATCHDOG_SECONDS = 2.0
# A presented approval card may only be resolved by the device it was
# shown to, and only while the presentation is fresh.
PRESENTED_APPROVAL_TTL_SECONDS = 900.0
MAX_PRESENTED_APPROVALS = 512
BUSY_MODES = ("steer", "interrupt", "queue")
# How long a busy=interrupt prompt waits for the running turn to stop
# before falling back to a queued follow-up.
BUSY_INTERRUPT_WAIT_SECONDS = 10.0
MAX_MESSAGE_CHARS = 100_000
# Inline base64 attachments ride WS frames: the attachment store accepts
# 10 MiB (~14M base64 chars), so the frame cap must cover that while
# staying under uvicorn's default 16 MiB ws_max_size.
MAX_WS_FRAME_CHARS = 15_000_000
DEFAULT_PROFILE = "default"
BOT_CHAT_TITLE = "Bot Chat"

# The composition root (api.py) injects how to reach the live LeoApp; tests
# inject a stub. Importing api.py here would be circular.
_app_provider: Callable[[], Any] | None = None


def set_app_provider(provider: Callable[[], Any] | None) -> None:
    global _app_provider
    _app_provider = provider


def _app() -> Any:
    if _app_provider is None:
        raise RuntimeError("LEO app not initialized")
    return _app_provider()


# --------------------------------------------------------------------------
# Configuration resolution
# --------------------------------------------------------------------------

@dataclass(frozen=True)
class CompatConfig:
    enabled: bool
    username: str
    password: str | None
    session_secret: str | None
    session_token: str | None
    session_ttl_seconds: int

    @property
    def configured(self) -> bool:
        return bool(self.enabled and self.username and self.password)


def _env_bool(name: str) -> bool | None:
    raw = os.getenv(name)
    if raw is None:
        return None
    token = raw.strip().lower()
    if token in {"1", "true", "yes", "on"}:
        return True
    if token in {"0", "false", "no", "off"}:
        return False
    # Fail closed on a typo, and say so once per process.
    _LOG.warning("dashboard compat: %s=%r is not a boolean; treating as off", name, raw)
    return False


def resolve_config() -> CompatConfig:
    """Live adapter config: leo.yaml via the app settings, env wins.

    Read per request so enabling/disabling never needs a code change, and a
    password rotation takes effect for new sign-ins immediately. Secrets are
    read from the environment only and are never logged or returned.
    """
    cfg: Any = None
    try:
        settings = _app().settings
        # Legacy config key from the first (Conduit-framed) draft.
        cfg = getattr(settings, "dashboard_compat", None) or getattr(
            settings, "conduit_bridge", None
        )
    except Exception:  # noqa: BLE001 - app not up yet; env-only resolution
        cfg = None
    if cfg is None:
        from ..config import Settings

        cfg = Settings.load().dashboard_compat

    # LEO_CONDUIT_* names from the first draft remain as aliases; the
    # dashboard-compat names win when both are set.
    def _secret(env_name: str, legacy_name: str, default_name: str) -> str | None:
        value = os.getenv(env_name)
        if value:
            return value
        # Legacy alias only when the configured name IS the default name;
        # an operator who named a custom variable (even one that merely
        # starts with LEO_DASHBOARD_COMPAT_) gets exactly that variable.
        if env_name == default_name:
            return os.getenv(legacy_name) or None
        return None

    enabled = _env_bool("LEO_DASHBOARD_COMPAT_ENABLED")
    if enabled is None:
        enabled = _env_bool("LEO_CONDUIT_BRIDGE_ENABLED")
    if enabled is None:
        enabled = bool(getattr(cfg, "enabled", False))
    username = (
        os.getenv("LEO_DASHBOARD_COMPAT_USERNAME")
        or os.getenv("LEO_CONDUIT_USERNAME")
        or os.getenv("LEO_CONDUIT_BRIDGE_USERNAME")
        or str(getattr(cfg, "username", "") or "")
    ).strip()
    password = _secret(
        str(getattr(cfg, "password_env", "LEO_DASHBOARD_COMPAT_PASSWORD")),
        "LEO_CONDUIT_PASSWORD",
        "LEO_DASHBOARD_COMPAT_PASSWORD",
    )
    session_secret = _secret(
        str(getattr(cfg, "session_secret_env", "LEO_DASHBOARD_COMPAT_SESSION_SECRET")),
        "LEO_CONDUIT_SESSION_SECRET",
        "LEO_DASHBOARD_COMPAT_SESSION_SECRET",
    )
    session_token = _secret(
        str(getattr(cfg, "session_token_env", "LEO_DASHBOARD_COMPAT_SESSION_TOKEN")),
        "LEO_CONDUIT_SESSION_TOKEN",
        "LEO_DASHBOARD_COMPAT_SESSION_TOKEN",
    )
    ttl = int(getattr(cfg, "session_ttl_seconds", 30 * 86400) or 30 * 86400)
    return CompatConfig(
        enabled=enabled,
        username=username,
        password=password,
        session_secret=session_secret,
        session_token=session_token,
        session_ttl_seconds=max(3600, min(ttl, 365 * 86400)),
    )


def _require_enabled() -> CompatConfig:
    cfg = resolve_config()
    if not cfg.enabled:
        raise HTTPException(404, "not found")
    if not cfg.configured:
        # The operator turned it on but credentials are missing: fail closed
        # with a diagnosable answer instead of pretending to be a dashboard.
        raise HTTPException(
            503,
            "dashboard compatibility is enabled but username/password are not configured",
        )
    return cfg


# --------------------------------------------------------------------------
# Audit + rate limiting
# --------------------------------------------------------------------------

async def _audit(
    action: str,
    *,
    actor: str,
    resource: str = "",
    decision: str = "allowed",
    reason: str = "",
    metadata: dict[str, Any] | None = None,
) -> None:
    """Best-effort audit row; never carries a secret value."""
    try:
        await db.execute(
            "INSERT INTO audit_log(ts,actor,action,resource,risk,decision,reason,metadata) "
            "VALUES(?,?,?,?,?,?,?,?)",
            (
                utcnow(), actor, action, resource, "high", decision, reason,
                json.dumps(metadata or {}, ensure_ascii=False),
            ),
        )
    except Exception:  # noqa: BLE001 - audit must not break sign-in
        _LOG.warning("dashboard compat audit write failed for %s", action, exc_info=True)


class _LoginRateLimiter:
    """Bounded credential evaluation for password login.

    Only failures count toward the caps, but the caps now bound
    *evaluation*, not just the failure response: an attempt sleeps the
    progressive delay before its credential is checked, inside a gate
    that admits only ``LOGIN_MAX_CONCURRENT_EVALUATIONS`` evaluations at
    once (plus a bounded queue), so parallel guessing queues behind the
    delay instead of parallelising it away. Behind Tailscale Serve every
    client shares one ``client_host``, so someone else's failures must
    not lock the owner out: a correct credential is delayed by at most
    the delay cap plus the bounded queue, then succeeds. Only a
    sustained flood that keeps the queue full can also refuse the owner
    429 unevaluated, until the queue drains — the bounded-queue
    trade-off, mitigated by Tailscale-only exposure.
    """

    def __init__(self) -> None:
        self._failures_by_key: dict[str, list[float]] = {}
        self._failures_by_user: dict[str, list[float]] = {}
        self._global_failures: list[float] = []
        self._inflight = 0
        self._inflight_lock = threading.Lock()
        # Process-wide, not per-event-loop: the bound must hold however
        # requests are scheduled, so a threading semaphore poll-acquired
        # from async code (login is rare; 5 ms polling is free).
        self._semaphore = threading.BoundedSemaphore(
            LOGIN_MAX_CONCURRENT_EVALUATIONS
        )

    @contextlib.asynccontextmanager
    async def evaluation_slot(self):
        """Yield True inside a bounded evaluation slot, False if full.

        False means the attempt must be refused unevaluated (429): both
        the concurrent slots and the bounded queue behind them are taken.
        """
        capacity = (
            LOGIN_MAX_CONCURRENT_EVALUATIONS + LOGIN_MAX_QUEUED_EVALUATIONS
        )
        # Decide overflow under the lock, but yield only after releasing
        # it: the refused body awaits (the audit DB write), and a login
        # finishing meanwhile takes this lock in its finally — holding
        # the threading lock across that await would block the event
        # loop on the finishing login and deadlock the whole API. The
        # lock is only ever held for these synchronous counter updates.
        with self._inflight_lock:
            overflow = self._inflight >= capacity
            if not overflow:
                self._inflight += 1
        if overflow:
            yield False
            return
        acquired = False
        try:
            while not self._semaphore.acquire(blocking=False):
                await asyncio.sleep(0.005)
            acquired = True
            yield True
        finally:
            if acquired:
                self._semaphore.release()
            with self._inflight_lock:
                self._inflight -= 1

    def _prune(self, stamps: list[float], now: float) -> list[float]:
        cutoff = now - LOGIN_RATE_WINDOW_SECONDS
        return [stamp for stamp in stamps if stamp > cutoff]

    def failure_counts(self, key: str, username: str) -> tuple[int, int, int]:
        """(per client+username, per username, global) failures in window."""
        now = time.monotonic()
        self._global_failures = self._prune(self._global_failures, now)
        by_key = self._prune(self._failures_by_key.get(key, []), now)
        self._failures_by_key[key] = by_key
        by_user = self._prune(self._failures_by_user.get(username, []), now)
        self._failures_by_user[username] = by_user
        return len(by_key), len(by_user), len(self._global_failures)

    @staticmethod
    def delay_for(user_failures: int) -> float:
        """Progressive delay slept before evaluating a login attempt."""
        if user_failures < LOGIN_DELAY_AFTER_FAILURES:
            return 0.0
        exponent = min(user_failures - LOGIN_DELAY_AFTER_FAILURES, 6)
        return min(
            LOGIN_DELAY_BASE_SECONDS * (2 ** exponent),
            LOGIN_DELAY_MAX_SECONDS,
        )

    def record_failure(self, key: str, username: str) -> None:
        now = time.monotonic()
        for table, name in (
            (self._failures_by_key, key),
            (self._failures_by_user, username),
        ):
            stamps = self._prune(table.get(name, []), now)
            stamps.append(now)
            table[name] = stamps
            if len(table) > 1024:  # bound memory under address churn
                oldest = sorted(table, key=lambda k: table[k][-1])
                for stale in oldest[: len(table) - 1024]:
                    table.pop(stale, None)
        self._global_failures = self._prune(self._global_failures, now)
        self._global_failures.append(now)

    def record_success(self, key: str, username: str) -> None:
        # The owner is in: their own failure windows clear. The global
        # window stays, so a success does not refill an attacker's budget;
        # at most it delays the next evaluation by the capped delay.
        self._failures_by_key.pop(key, None)
        self._failures_by_user.pop(username, None)


_login_limiter = _LoginRateLimiter()


# --------------------------------------------------------------------------
# Device sessions (revocable, hashed at rest) + signed cookie + WS tickets
# --------------------------------------------------------------------------

_SESSION_KV_PREFIX = "dashboard-compat:session:"
# Per-process fallback signing secret: sessions simply do not survive a
# restart unless the operator sets LEO_DASHBOARD_COMPAT_SESSION_SECRET.
_ephemeral_secret = secrets.token_hex(32)


def _signing_secret(cfg: CompatConfig) -> bytes:
    return (cfg.session_secret or _ephemeral_secret).encode("utf-8")


def _session_key(session_id: str) -> str:
    digest = hashlib.sha256(session_id.encode("utf-8")).hexdigest()
    return f"{_SESSION_KV_PREFIX}{digest}"


def _cookie_value(cfg: CompatConfig, session_id: str) -> str:
    mac = hmac.new(
        _signing_secret(cfg), session_id.encode("utf-8"), hashlib.sha256
    ).hexdigest()
    return f"{session_id}.{mac}"


def _digest_equal(supplied: str, expected: str) -> bool:
    """Constant-time compare that never raises on non-ASCII input.

    ``hmac.compare_digest`` on ``str`` raises ``TypeError`` for non-ASCII,
    which would turn a junk cookie/header into a 500 instead of a 401.
    """
    return hmac.compare_digest(
        str(supplied).encode("utf-8"), str(expected).encode("utf-8")
    )


def _session_id_from_cookie(cfg: CompatConfig, raw: str | None) -> str | None:
    if not raw or "." not in raw:
        return None
    session_id, _, mac = raw.partition(".")
    if not session_id or not mac:
        return None
    expected = hmac.new(
        _signing_secret(cfg), session_id.encode("utf-8"), hashlib.sha256
    ).hexdigest()
    if not _digest_equal(mac, expected):
        return None
    return session_id


def _auth_fingerprint(cfg: CompatConfig, via: str) -> str:
    """Bind a principal/session to the credential it authenticated with.

    Keyed by the session signing secret, so rotating the password, the
    session token, the username, or the signing secret changes the
    fingerprint and every principal minted under the old credential stops
    validating — including live sockets and outstanding WS tickets.
    """
    secret = cfg.password if via == "cookie" else cfg.session_token
    material = f"{via}\0{cfg.username}\0{secret or ''}".encode("utf-8")
    return hmac.new(_signing_secret(cfg), material, hashlib.sha256).hexdigest()


@dataclass(frozen=True)
class Principal:
    username: str
    device_id: str  # short hash of the session id, safe to log/show
    via: str  # "cookie" | "session-token"
    # Hashed kv key of the device session (cookie principals only); the
    # raw session id never rides on the principal.
    session_key: str | None = None
    # Credential fingerprint at authentication time; revalidated on WS
    # connect and per RPC so rotation/disable cuts live access.
    auth_fingerprint: str = ""
    # Revocation epoch at authentication time. Revoke-all bumps the
    # persisted epoch, so every principal minted before it — cookie or
    # session-token, ticket or live socket — stops validating.
    revocation_epoch: int = 0
    # Per-device epoch for session-token principals: token logout bumps
    # only that device's epoch, cutting its tickets/sockets.
    device_revocation_epoch: int = 0

    @property
    def actor(self) -> str:
        return f"dashboard:{self.username}"


async def _create_device_session(
    cfg: CompatConfig, *, username: str, user_agent: str
) -> tuple[str, str]:
    """Mint a revocable device session. Returns (session_id, device_id)."""
    session_id = secrets.token_urlsafe(32)
    now = time.time()
    record = {
        "username": username,
        "created_at": now,
        "expires_at": now + cfg.session_ttl_seconds,
        "last_seen_at": now,
        # The operator's own device label, bounded and control-free.
        "device": re.sub(r"[^\x20-\x7e]", "", user_agent or "")[:80],
        "revoked": False,
        # Password/username/signing-secret rotation invalidates the row.
        "auth_fingerprint": _auth_fingerprint(cfg, "cookie"),
    }
    await db.execute(
        "INSERT INTO kv(key,value,updated_at) VALUES(?,?,?) "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
        (_session_key(session_id), json.dumps(record), utcnow()),
    )
    device_id = hashlib.sha256(session_id.encode("utf-8")).hexdigest()[:12]
    return session_id, device_id


async def _lookup_device_session_by_key(
    session_key: str,
) -> dict[str, Any] | None:
    row = await db.fetchone(
        "SELECT value FROM kv WHERE key=?", (session_key,)
    )
    if not row:
        return None
    try:
        record = json.loads(row["value"])
    except (TypeError, ValueError):
        return None
    if not isinstance(record, dict) or record.get("revoked"):
        return None
    if float(record.get("expires_at") or 0) <= time.time():
        return None
    return record


async def _lookup_device_session(session_id: str) -> dict[str, Any] | None:
    return await _lookup_device_session_by_key(_session_key(session_id))


def _device_record_valid(
    record: dict[str, Any] | None, cfg: CompatConfig
) -> bool:
    """A device row is live only under the credential that minted it.

    Rows without a fingerprint (minted before this binding existed) are
    refused: one fresh sign-in is cheaper than a rotation that does not
    actually cut anyone off.
    """
    if record is None:
        return False
    if str(record.get("username") or "") != cfg.username:
        return False
    return _digest_equal(
        str(record.get("auth_fingerprint") or ""),
        _auth_fingerprint(cfg, "cookie"),
    )


# Persisted revocation state: the epoch revoke-all bumps, plus the
# session-token cuts. A static shared token has no session row to revoke,
# so revoke-all records the token fingerprint it cut: that token stops
# authenticating (new connections included, not just outstanding tickets)
# until the operator rotates it, which changes the fingerprint. Token
# logout records the same cut for one device only. Persisted in kv so a
# restart does not resurrect a cut token; fingerprints are HMACs keyed by
# the signing secret, never the token itself.
_REVOCATION_KV_KEY = "dashboard-compat:revocation"

# Serialises revocation (logout / revoke-all) against the irreversible
# step of an in-flight RPC (approval resolve, steer/follow-up enqueue,
# turn creation): whichever takes the lock first wins, and the loser
# revalidates against the winner's state instead of completing anyway.
_revocation_thread_lock = threading.Lock()


@contextlib.asynccontextmanager
async def _revocation_guard():
    """Hold the process-wide revocation lock from async code.

    A threading lock (poll-acquired) rather than an asyncio lock, so the
    serialisation holds across event loops/threads however the server
    schedules HTTP vs WebSocket work. Holders never nest it.
    """
    while not _revocation_thread_lock.acquire(blocking=False):
        await asyncio.sleep(0.005)
    try:
        yield
    finally:
        _revocation_thread_lock.release()


@contextlib.asynccontextmanager
async def _revocation_checked(
    principal: Principal, conn: Any | None = None
):
    """Yield whether authority still holds, under the revocation lock.

    For an irreversible step (slash dispatch, a session mutation): the
    caller performs it inside this block only when the yielded value is
    True, so a revoke-all/logout that landed while the request was in
    flight wins instead of the mutation completing anyway, and one
    arriving during the step waits for the lock and then cuts whatever
    remains. Callers raise their own transport error on False.
    """
    async with _revocation_guard():
        yield (conn is None or not conn.closed) and (
            await _principal_still_valid(principal)
        )


async def _revocation_state() -> dict[str, Any]:
    """Persisted revocation state, failing closed when unreadable.

    ``unavailable`` is True on a DB error or a corrupt/mistyped row.
    Callers must not treat that as "nothing was ever revoked": a
    session-token principal has no device row, so its cut lives only
    here and token auth/validation refuse while the state is
    unavailable. Cookie principals still validate against their device
    row (revoke-all revokes those rows individually), so a fresh
    password sign-in keeps working and revoke-all can rewrite a
    corrupt row — the owner's recovery path.
    """
    state: dict[str, Any] = {
        "epoch": 0,
        "token_cut_fingerprint": "",
        "token_device_cuts": {},
        "token_device_epochs": {},
        "unavailable": False,
    }
    try:
        row = await db.fetchone(
            "SELECT value FROM kv WHERE key=?", (_REVOCATION_KV_KEY,)
        )
    except Exception:  # noqa: BLE001 - unreadable: fail closed, see above
        _LOG.warning("dashboard compat revocation state unreadable", exc_info=True)
        state["unavailable"] = True
        return state
    if not row:
        return state
    try:
        stored = json.loads(row["value"])
    except (TypeError, ValueError):
        stored = None
    if not isinstance(stored, dict):
        _LOG.warning("dashboard compat revocation state is corrupt")
        state["unavailable"] = True
        return state
    state.update({
        k: v for k, v in stored.items() if k in state and k != "unavailable"
    })
    try:
        state["epoch"] = int(state["epoch"])
        if not isinstance(state["token_cut_fingerprint"], str):
            raise TypeError("token_cut_fingerprint")
        if not isinstance(state["token_device_cuts"], dict) or not all(
            isinstance(v, str) for v in state["token_device_cuts"].values()
        ):
            raise TypeError("token_device_cuts")
        if not isinstance(state["token_device_epochs"], dict):
            raise TypeError("token_device_epochs")
        state["token_device_epochs"] = {
            k: int(v) for k, v in state["token_device_epochs"].items()
        }
    except (TypeError, ValueError):
        _LOG.warning("dashboard compat revocation state is corrupt")
        return {**state, "epoch": 0, "token_cut_fingerprint": "",
                "token_device_cuts": {}, "token_device_epochs": {},
                "unavailable": True}
    return state


async def _save_revocation_state(state: dict[str, Any]) -> None:
    # ``unavailable`` is a read-side signal, never persisted.
    persisted = {k: v for k, v in state.items() if k != "unavailable"}
    await db.execute(
        "INSERT INTO kv(key,value,updated_at) VALUES(?,?,?) "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value, "
        "updated_at=excluded.updated_at",
        (_REVOCATION_KV_KEY, json.dumps(persisted), utcnow()),
    )


def _token_device_id(user_agent: str, client_host: str) -> str:
    """Distinct device id per session-token client, as far as visible.

    The token itself is shared, so the only client signal is the
    user-agent plus source host (behind Tailscale Serve the host is
    shared, the user-agent usually is not). This keeps presented-
    approval binding and token logout per client instead of collapsing
    every token client into one device.
    """
    material = f"{client_host}\0{user_agent or ''}".encode("utf-8")
    return "token-" + hashlib.sha256(material).hexdigest()[:12]


async def _token_principal(
    cfg: CompatConfig, *, user_agent: str, client_host: str
) -> Principal | None:
    """Mint a session-token principal, unless that token/device was cut."""
    fingerprint = _auth_fingerprint(cfg, "session-token")
    state = await _revocation_state()
    if state["unavailable"]:
        # Fail closed: a cut token must not resurrect just because the
        # revocation row is unreadable. Cookie sign-in still works.
        return None
    if state["token_cut_fingerprint"] and _digest_equal(
        str(state["token_cut_fingerprint"]), fingerprint
    ):
        return None
    device_id = _token_device_id(user_agent, client_host)
    cut = str(state["token_device_cuts"].get(device_id) or "")
    if cut and _digest_equal(cut, fingerprint):
        return None
    try:
        device_epoch = int(state["token_device_epochs"].get(device_id) or 0)
    except (TypeError, ValueError):
        device_epoch = 0
    return Principal(
        username=cfg.username, device_id=device_id, via="session-token",
        auth_fingerprint=fingerprint,
        revocation_epoch=state["epoch"],
        device_revocation_epoch=device_epoch,
    )


async def _principal_still_valid(
    principal: Principal, cfg: CompatConfig | None = None
) -> bool:
    """Revalidate a minted principal against live config + device row.

    This is what makes revocation real: WS tickets and established
    sockets carry a principal snapshot, so connect and every RPC re-check
    that the adapter is still configured, the credential fingerprint still
    matches (no password/token/username/secret rotation), and the device
    session row is still present, unrevoked and unexpired.
    """
    if cfg is None:
        cfg = resolve_config()
    if not cfg.configured:
        return False
    if principal.username != cfg.username:
        return False
    if not _digest_equal(
        principal.auth_fingerprint, _auth_fingerprint(cfg, principal.via)
    ):
        return False
    state = await _revocation_state()
    if state["unavailable"] and principal.via == "session-token":
        # Fail closed for token principals (no device row to fall back
        # on); cookie principals below still check their device row,
        # which revoke-all revokes individually.
        return False
    if not state["unavailable"] and (
        principal.revocation_epoch != state["epoch"]
    ):
        return False
    if principal.via == "session-token":
        if not cfg.session_token:
            return False
        fingerprint = _auth_fingerprint(cfg, "session-token")
        if state["token_cut_fingerprint"] and _digest_equal(
            str(state["token_cut_fingerprint"]), fingerprint
        ):
            return False
        cut = str(state["token_device_cuts"].get(principal.device_id) or "")
        if cut and _digest_equal(cut, fingerprint):
            return False
        try:
            device_epoch = int(
                state["token_device_epochs"].get(principal.device_id) or 0
            )
        except (TypeError, ValueError):
            device_epoch = 0
        return principal.device_revocation_epoch == device_epoch
    if not principal.session_key:
        return False
    record = await _lookup_device_session_by_key(principal.session_key)
    return _device_record_valid(record, cfg)


async def _revoke_device_session(session_id: str) -> bool:
    record = await _lookup_device_session(session_id)
    if record is None:
        return False
    record["revoked"] = True
    await db.execute(
        "UPDATE kv SET value=?, updated_at=? WHERE key=?",
        (json.dumps(record), utcnow(), _session_key(session_id)),
    )
    return True


# Single-use WS tickets, in memory like the SSE stream tokens in api.py.
# A ticket carries the principal snapshot, but consuming it revalidates
# that principal (device row + credential fingerprint), so a ticket minted
# just before a revocation/rotation cannot connect afterwards.
_ws_tickets: dict[str, tuple[float, Principal]] = {}

# Established WS connections, so revoke-all/logout can close live sockets
# (and cancel their turns) instead of only refusing the next sign-in.
# Config-side cuts with no event to hook (disable, rotation, expiry) are
# caught by per-RPC revalidation in the socket loop.
_live_connections: set[Any] = set()


async def _close_live_connections(
    predicate: Callable[[Principal], bool] | None = None,
) -> int:
    closed = 0
    for conn in list(_live_connections):
        if predicate is not None and not predicate(conn.principal):
            continue
        _live_connections.discard(conn)
        conn.close()  # cancels turns, settles pending server requests
        with contextlib.suppress(Exception):
            await conn.ws.close(code=4401)
        closed += 1
    return closed


def _mint_ws_ticket(principal: Principal) -> str:
    now = time.monotonic()
    for ticket, (expires, _) in tuple(_ws_tickets.items()):
        if expires <= now:
            _ws_tickets.pop(ticket, None)
    while len(_ws_tickets) >= MAX_WS_TICKETS:
        oldest = min(_ws_tickets, key=lambda key: _ws_tickets[key][0])
        _ws_tickets.pop(oldest, None)
    ticket = secrets.token_urlsafe(32)
    _ws_tickets[ticket] = (now + WS_TICKET_TTL_SECONDS, principal)
    return ticket


def _consume_ws_ticket(ticket: str | None) -> Principal | None:
    if not ticket or not isinstance(ticket, str) or len(ticket) > 256:
        return None
    record = _ws_tickets.pop(ticket, None)
    if record is None or record[0] <= time.monotonic():
        return None
    return record[1]


async def _authenticate(request: Request, cfg: CompatConfig) -> Principal:
    """Cookie session or X-Hermes-Session-Token; 401 otherwise."""
    token = request.headers.get("x-hermes-session-token", "")
    if cfg.session_token and token and _digest_equal(token, cfg.session_token):
        principal = await _token_principal(
            cfg,
            user_agent=request.headers.get("user-agent", ""),
            client_host=request.client.host if request.client else "unknown",
        )
        if principal is not None:
            return principal
        # Token cut by revoke-all/logout: fall through to the cookie, so
        # a device that also holds a live cookie session is not stranded.
    session_id = _session_id_from_cookie(cfg, request.cookies.get(COOKIE_NAME))
    if session_id:
        record = await _lookup_device_session(session_id)
        if _device_record_valid(record, cfg):
            device_id = hashlib.sha256(session_id.encode("utf-8")).hexdigest()[:12]
            state = await _revocation_state()
            return Principal(
                username=cfg.username, device_id=device_id, via="cookie",
                session_key=_session_key(session_id),
                auth_fingerprint=_auth_fingerprint(cfg, "cookie"),
                revocation_epoch=state["epoch"],
            )
    raise HTTPException(401, "unauthorized")


def _require_same_origin(request: Request) -> None:
    """CSRF guard for cookie-authenticated writes.

    Native dashboard clients send no Origin; a hidden-page fetch sends the
    dashboard's own origin. A cross-site browser POST is rejected.
    """
    site = (request.headers.get("sec-fetch-site") or "").strip().lower()
    if site and site not in ("same-origin", "none"):
        raise HTTPException(403, "cross-site request rejected")
    origin = (request.headers.get("origin") or "").strip().rstrip("/").lower()
    if not origin:
        return
    host = (request.headers.get("host") or "").strip().lower()
    if host and origin in (f"http://{host}", f"https://{host}"):
        return
    raise HTTPException(403, "cross-origin request rejected")


def _cookie_secure(request: Request) -> bool:
    # Some dashboard clients drop a Secure cookie received over plain
    # http, so only set it
    # when the request actually arrived over https (directly or via the
    # Tailscale Serve TLS terminator).
    if request.url.scheme == "https":
        return True
    forwarded = (request.headers.get("x-forwarded-proto") or "").strip().lower()
    return forwarded.split(",")[0].strip() == "https"


# --------------------------------------------------------------------------
# Auth REST: discovery, password login, WS ticket, device sessions
# --------------------------------------------------------------------------

@router.get("/api/auth/providers")
async def auth_providers() -> dict[str, Any]:
    cfg = _require_enabled()
    providers: list[dict[str, Any]] = [
        {
            "name": "basic",
            "display_name": "LEO password",
            "supports_password": True,
            "supports_session": True,
        }
    ]
    return {"providers": providers, "auth_flows": []}


@router.get("/api/auth/me")
async def auth_me(request: Request) -> dict[str, Any]:
    """Signed-in identity probe dashboard clients use after login."""
    cfg = _require_enabled()
    principal = await _authenticate(request, cfg)
    return {
        "authenticated": True,
        "username": principal.username,
        "user": {"username": principal.username},
        "provider": "basic" if principal.via == "cookie" else "session_token",
        "device_id": principal.device_id,
    }


@router.get("/api/status")
async def dashboard_status(request: Request) -> dict[str, Any]:
    cfg = _require_enabled()
    # Discovery shape stays Hermes-like, but version/model are operator
    # detail: only an authenticated adapter principal sees them. An
    # unauthenticated probe learns that a gateway answers and how to sign
    # in, nothing about what runs behind it.
    authenticated = False
    try:
        await _authenticate(request, cfg)
        authenticated = True
    except HTTPException:
        authenticated = False
    version = ""
    model = ""
    if authenticated:
        try:
            from .. import __version__

            version = __version__
            app = _app()
            default = app.settings.models.default
            slot = app.settings.models.providers.get(default)
            model = str(getattr(slot, "model", "") or default or "")
        except Exception:  # noqa: BLE001 - status must answer during startup
            pass
    auth_providers = ["basic"]
    if cfg.session_token:
        auth_providers.append("session_token")
    result: dict[str, Any] = {
        "status": "ok",
        "version": version,
        "gateway_running": True,
        "gateway_state": "running",
        # Dashboard discovery flag: clients use it to recognise a Hermes
        # dashboard and to offer password sign-in (no browser/OAuth flow
        # is offered here, so auth_flows stays empty).
        "auth_required": True,
        "auth_providers": auth_providers,
        "auth_flows": [],
        "model": model,
        "profile": DEFAULT_PROFILE,
    }
    if authenticated:
        result["adapter"] = "leo-dashboard-compat"
    return result


@router.post("/auth/password-login")
async def password_login(request: Request) -> JSONResponse:
    cfg = _require_enabled()
    _require_same_origin(request)
    try:
        payload = await request.json()
    except Exception:  # noqa: BLE001 - malformed JSON is a client error
        raise HTTPException(400, "request body must be JSON")
    if not isinstance(payload, dict):
        raise HTTPException(400, "request body must be a JSON object")
    username = str(payload.get("username") or "")
    supplied = payload.get("password")
    supplied = supplied if isinstance(supplied, str) else ""
    client_host = request.client.host if request.client else "unknown"
    rate_user = username[:64].lower()
    rate_key = f"{client_host}:{rate_user}"
    # Bounded evaluation: at most LOGIN_MAX_CONCURRENT_EVALUATIONS
    # credentials are checked at once, a bounded number queue behind
    # them, and the progressive delay is slept BEFORE the check, inside
    # the gate. Parallel guessing therefore queues behind the delay
    # instead of parallelising it away, and a correct guess is only ever
    # found at the throttled rate. The failure caps alone never lock the
    # owner out (delayed by at most the delay cap plus the bounded
    # queue; behind Tailscale Serve the owner and an attacker share one
    # client_host) — only a flood keeping the queue full can also 429
    # the owner until it drains.
    async with _login_limiter.evaluation_slot() as admitted:
        if not admitted:
            await _audit(
                "dashboard_compat.login", actor=f"dashboard:{username[:64]}",
                resource=client_host, decision="denied",
                reason="login evaluation queue full",
            )
            return JSONResponse(
                {"detail": "too many login attempts; try again shortly"},
                status_code=429,
            )
        key_failures, user_failures, global_failures = (
            _login_limiter.failure_counts(rate_key, rate_user)
        )
        # Per-username failures drive the delay; the global window only
        # joins in once it reaches its own cap, so rotating usernames
        # cannot dodge the throttle but ordinary global noise does not
        # delay the owner.
        global_excess = (
            global_failures - LOGIN_GLOBAL_RATE_LIMIT
            + LOGIN_DELAY_AFTER_FAILURES
        )
        delay = _login_limiter.delay_for(max(user_failures, global_excess))
        if delay:
            await asyncio.sleep(delay)
        # Compare digests of both fields, always both, so neither length
        # nor which field failed leaks through timing.
        user_ok = hmac.compare_digest(
            hashlib.sha256(username.encode("utf-8")).digest(),
            hashlib.sha256(cfg.username.encode("utf-8")).digest(),
        )
        pass_ok = hmac.compare_digest(
            hashlib.sha256(supplied.encode("utf-8")).digest(),
            hashlib.sha256((cfg.password or "").encode("utf-8")).digest(),
        )
        if not (user_ok and pass_ok):
            limited = (
                key_failures >= LOGIN_RATE_LIMIT
                or global_failures >= LOGIN_GLOBAL_RATE_LIMIT
            )
            _login_limiter.record_failure(rate_key, rate_user)
            await _audit(
                "dashboard_compat.login", actor=f"dashboard:{username[:64]}",
                resource=client_host, decision="denied",
                reason="rate limited" if limited else "bad credentials",
            )
            if limited:
                return JSONResponse(
                    {"detail": "too many login attempts; try again shortly"},
                    status_code=429,
                )
            return JSONResponse(
                {"detail": "invalid username or password"}, status_code=401
            )
        _login_limiter.record_success(rate_key, rate_user)
        session_id, device_id = await _create_device_session(
            cfg, username=cfg.username,
            user_agent=request.headers.get("user-agent", ""),
        )
        await _audit(
            "dashboard_compat.login", actor=f"dashboard:{cfg.username}",
            resource=client_host, reason="password login",
            metadata={"device_id": device_id},
        )
        response = JSONResponse({"ok": True, "username": cfg.username})
        response.set_cookie(
            COOKIE_NAME,
            _cookie_value(cfg, session_id),
            max_age=cfg.session_ttl_seconds,
            path="/",
            httponly=True,
            secure=_cookie_secure(request),
            samesite="lax",
        )
        return response


@router.post("/api/auth/ws-ticket")
async def ws_ticket(request: Request) -> dict[str, Any]:
    cfg = _require_enabled()
    _require_same_origin(request)
    principal = await _authenticate(request, cfg)
    return {
        "ticket": _mint_ws_ticket(principal),
        "expires_in": int(WS_TICKET_TTL_SECONDS),
    }


@router.post("/api/auth/logout")
async def logout(request: Request) -> JSONResponse:
    cfg = _require_enabled()
    _require_same_origin(request)
    principal = await _authenticate(request, cfg)
    # Under the revocation lock, so an in-flight RPC's irreversible step
    # either completes before the cut or revalidates against it.
    async with _revocation_guard():
        if principal.via == "session-token":
            # A static token has no session row: record a per-device cut
            # (persisted) and bump that device's epoch, so its tickets
            # and live sockets die and the same device cannot simply
            # reconnect with the header. Rotating the token (new
            # fingerprint) is what re-enables it; other token devices
            # and cookie sessions are untouched.
            state = await _revocation_state()
            if state["unavailable"]:
                # Never overwrite an unreadable revocation row from a
                # per-device logout: that could erase a revoke-all
                # token cut. Token auth already fails closed in this
                # state; revoke-all (cookie) is the recovery path.
                raise HTTPException(
                    503, "revocation state unavailable; use revoke-all"
                )
            epochs = state["token_device_epochs"]
            try:
                epochs[principal.device_id] = (
                    int(epochs.get(principal.device_id) or 0) + 1
                )
            except (TypeError, ValueError):
                epochs[principal.device_id] = 1
            state["token_device_cuts"][principal.device_id] = (
                _auth_fingerprint(cfg, "session-token")
            )
            await _save_revocation_state(state)
            closed = await _close_live_connections(
                lambda live: live.via == "session-token"
                and live.device_id == principal.device_id
            )
        else:
            session_id = _session_id_from_cookie(
                cfg, request.cookies.get(COOKIE_NAME)
            )
            closed = 0
            if session_id:
                await _revoke_device_session(session_id)
                session_key = _session_key(session_id)
                closed = await _close_live_connections(
                    lambda live: live.session_key == session_key
                )
    await _audit(
        "dashboard_compat.logout", actor=principal.actor, reason="logout",
        metadata={"device_id": principal.device_id, "sockets_closed": closed},
    )
    response = JSONResponse({"ok": True})
    if principal.via == "cookie":
        # Token logout must not strand a cookie session the same client
        # also holds: only cookie logout clears the cookie.
        response.delete_cookie(COOKIE_NAME, path="/")
    return response


@router.get("/api/auth/sessions")
async def list_device_sessions(request: Request) -> dict[str, Any]:
    """The operator's signed-in devices (ids are hashes, never session ids)."""
    cfg = _require_enabled()
    await _authenticate(request, cfg)
    rows = await db.fetchall(
        "SELECT key, value FROM kv WHERE key LIKE ?", (_SESSION_KV_PREFIX + "%",)
    )
    sessions = []
    now = time.time()
    for row in rows:
        try:
            record = json.loads(row["value"])
        except (TypeError, ValueError):
            continue
        if not isinstance(record, dict):
            continue
        sessions.append({
            "device_id": str(row["key"])[len(_SESSION_KV_PREFIX):][:12],
            "username": record.get("username"),
            "device": record.get("device", ""),
            "created_at": record.get("created_at"),
            "expires_at": record.get("expires_at"),
            "revoked": bool(record.get("revoked")),
            "expired": float(record.get("expires_at") or 0) <= now,
        })
    sessions.sort(key=lambda item: float(item.get("created_at") or 0), reverse=True)
    return {"sessions": sessions}


@router.post("/api/auth/sessions/revoke-all")
async def revoke_all_device_sessions(request: Request) -> dict[str, Any]:
    """Cut off every signed-in device (lost phone) without rotating password."""
    cfg = _require_enabled()
    _require_same_origin(request)
    principal = await _authenticate(request, cfg)
    # Under the revocation lock, so an in-flight RPC's irreversible step
    # either completes before the cut or revalidates against it.
    async with _revocation_guard():
        rows = await db.fetchall(
            "SELECT key, value FROM kv WHERE key LIKE ?",
            (_SESSION_KV_PREFIX + "%",),
        )
        revoked = 0
        for row in rows:
            try:
                record = json.loads(row["value"])
            except (TypeError, ValueError):
                continue
            if not isinstance(record, dict) or record.get("revoked"):
                continue
            record["revoked"] = True
            await db.execute(
                "UPDATE kv SET value=?, updated_at=? WHERE key=?",
                (json.dumps(record), utcnow(), row["key"]),
            )
            revoked += 1
        # Bump the persisted revocation epoch: every principal minted
        # before now (cookie or session-token) stops validating, so
        # outstanding tickets are refused and live sockets fail their
        # next frame. Record the session-token cut too, so the token
        # header cannot simply reconnect afterwards; rotating the token
        # (new fingerprint) is what re-enables token mode. A fresh
        # password sign-in after revoke-all works as before. This is
        # also the recovery path for a corrupt revocation row: device
        # rows are revoked above, sockets closed below, and the token
        # cut recorded here, so rewriting the row cannot resurrect
        # anything minted before now.
        state = await _revocation_state()
        state["epoch"] = int(state["epoch"]) + 1
        if cfg.session_token:
            state["token_cut_fingerprint"] = _auth_fingerprint(
                cfg, "session-token"
            )
        await _save_revocation_state(state)
        # Revocation must cut live access, not just the next sign-in:
        # close every established adapter socket (turns cancelled).
        closed = await _close_live_connections()
    await _audit(
        "dashboard_compat.sessions.revoke_all", actor=principal.actor,
        reason="revoked all device sessions",
        metadata={"revoked": revoked, "sockets_closed": closed},
    )
    return {"ok": True, "revoked": revoked, "sockets_closed": closed}


# --------------------------------------------------------------------------
# Sessions: LEO conversations in Hermes-dashboard shape
# --------------------------------------------------------------------------

def _meta(raw: Any) -> dict[str, Any]:
    if isinstance(raw, dict):
        return dict(raw)
    try:
        parsed = json.loads(raw or "{}")
    except (TypeError, ValueError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _epoch(value: Any) -> float | None:
    if isinstance(value, (int, float)):
        return float(value)
    text = str(value or "").strip()
    if not text:
        return None
    try:
        return datetime.fromisoformat(text.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


_SOURCE_MAP = {
    "telegram": "telegram",
    "whatsapp": "whatsapp",
    "whatsapp_web": "whatsapp",
    "api": "api",
    "web": "desktop",
    "dashboard": "desktop",
    "desktop": "desktop",
    "cli": "cli",
    "tui": "tui",
    "dashboard": "desktop",
    "cron": "cron",
    "scheduled": "cron",
}


def _session_row(record: dict[str, Any]) -> dict[str, Any]:
    meta = _meta(record.get("metadata"))
    title = str(meta.get("dashboard_title") or "").strip()
    if not title:
        first = str(record.get("first_user") or "").strip()
        title = first[:80] + ("…" if len(first) > 80 else "")
    preview = str(record.get("preview") or "").strip()
    preview = preview[:200] + ("…" if len(preview) > 200 else "")
    channel = str(record.get("channel") or "")
    profile = str(meta.get("dashboard_profile") or DEFAULT_PROFILE)
    return {
        "id": record["id"],
        "session_id": record["id"],
        "stored_session_id": record["id"],
        "title": title or "Untitled conversation",
        "preview": preview,
        "profile": profile,
        "source": _SOURCE_MAP.get(channel, channel or "desktop"),
        "message_count": int(record.get("message_count") or 0),
        "created_at": _epoch(record.get("created_at")),
        "updated_at": _epoch(record.get("updated_at")),
        "last_active": _epoch(record.get("updated_at")),
        "archived": bool(meta.get("dashboard_archived")),
        "pinned": bool(meta.get("dashboard_pinned")),
        "hidden": bool(meta.get("dashboard_hidden")),
        "model": str(meta.get("dashboard_model") or ""),
    }


_SESSION_SELECT = """
    SELECT c.id, c.channel, c.subject, c.created_at, c.updated_at, c.metadata,
           (SELECT COUNT(*) FROM messages m WHERE m.conversation_id = c.id)
               AS message_count,
           (SELECT m.content FROM messages m WHERE m.conversation_id = c.id
             AND m.role = 'user' ORDER BY m.id LIMIT 1) AS first_user,
           (SELECT m.content FROM messages m WHERE m.conversation_id = c.id
             ORDER BY m.id DESC LIMIT 1) AS preview
    FROM conversations c
"""


async def _list_sessions(
    *,
    profile: str | None = None,
    limit: int = 200,
    offset: int = 0,
    min_messages: int = 0,
    archived: str = "exclude",
    title: str | None = None,
    include_hidden: bool = False,
    source: str | None = None,
) -> list[dict[str, Any]]:
    # Over-fetch then filter in Python: title/archive/hidden/profile live in
    # conversation metadata JSON, and the operator's conversation count is
    # small. Bounded so a huge history cannot make this unbounded.
    capped = max(1, min(int(limit), 500))
    rows = await db.fetchall(
        _SESSION_SELECT + " ORDER BY c.updated_at DESC, c.rowid DESC LIMIT ?",
        (max(capped + max(0, int(offset)), capped) * 4 + 100,),
    )
    sessions: list[dict[str, Any]] = []
    for row in rows:
        record = dict(row)
        meta = _meta(record.get("metadata"))
        session = _session_row(record)
        if session["message_count"] < max(0, int(min_messages)):
            # The canonical Bot Chat is addressable before its first message.
            if not (title and session["title"] == title):
                continue
        if archived == "exclude" and session["archived"]:
            continue
        if archived == "only" and not session["archived"]:
            continue
        if session["hidden"] and not include_hidden and not title:
            continue
        if title and session["title"] != title:
            continue
        if source and session["source"] != source:
            continue
        if profile and profile != "all" and session["profile"] != profile:
            continue
        sessions.append(session)
    start = max(0, int(offset))
    return sessions[start:start + capped]


async def _get_session_record(session_id: str) -> dict[str, Any] | None:
    row = await db.fetchone(
        _SESSION_SELECT + " WHERE c.id = ?", (session_id,)
    )
    return dict(row) if row else None


async def _update_session_meta(session_id: str, updates: dict[str, Any]) -> bool:
    async with db.transaction() as conn:
        cursor = await conn.execute(
            "SELECT metadata FROM conversations WHERE id=?", (session_id,)
        )
        row = await cursor.fetchone()
        if row is None:
            return False
        meta = _meta(row["metadata"])
        for key, value in updates.items():
            if value is None:
                meta.pop(key, None)
            else:
                meta[key] = value
        await conn.execute(
            "UPDATE conversations SET metadata=?, updated_at=? WHERE id=?",
            (json.dumps(meta, ensure_ascii=False), utcnow(), session_id),
        )
    return True


def _redacted(value: Any) -> Any:
    """Adapter principals are not the api-token: scrub preview credentials."""
    return redact_preview_content(value)


@router.get("/api/profiles/sessions")
async def profiles_sessions(request: Request) -> dict[str, Any]:
    cfg = _require_enabled()
    await _authenticate(request, cfg)
    params = request.query_params
    def _int(name: str, default: int) -> int:
        try:
            return int(params.get(name) or default)
        except ValueError:
            return default
    sessions = await _list_sessions(
        profile=params.get("profile"),
        limit=_int("limit", 200),
        offset=_int("offset", 0),
        min_messages=_int("min_messages", 0),
        archived=(params.get("archived") or "exclude").strip().lower(),
        include_hidden=(params.get("include_hidden") or "").lower() in ("1", "true"),
        source=(params.get("source") or "").strip() or None,
    )
    return _redacted({"sessions": sessions})


def _message_row(record: dict[str, Any]) -> dict[str, Any]:
    meta = _meta(record.get("metadata"))
    role = str(record.get("role") or "assistant")
    content = str(record.get("content") or "")
    row: dict[str, Any] = {
        "id": int(record["id"]),
        "row_id": int(record["id"]),
        "role": role,
        "content": content,
        "timestamp": _epoch(record.get("created_at")),
        "created_at": record.get("created_at"),
    }
    if role == "assistant":
        calls = meta.get("tool_calls")
        if isinstance(calls, list) and calls:
            row["tool_calls"] = [
                call for call in calls if isinstance(call, dict)
            ]
    if role == "tool":
        if meta.get("name"):
            row["name"] = str(meta["name"])
        if meta.get("tool_call_id"):
            row["tool_call_id"] = str(meta["tool_call_id"])
        opener = meta.get("tool_call")
        if isinstance(opener, dict) and opener.get("name"):
            # The assistant opener was not persisted; carry the call on the
            # result row so the client can still draw the tool card.
            row.setdefault("name", str(opener["name"]))
            row["args"] = opener.get("arguments")
    return row


async def _session_messages(
    session_id: str, *, limit: int | None = None, offset: int = 0
) -> dict[str, Any] | None:
    from .conversation_feed import load_conversation_feed, sanitize_conversation_feed

    feed = await load_conversation_feed(session_id, 0, limit=None)
    if feed is None:
        return None
    feed = sanitize_conversation_feed(feed, "dashboard")
    messages = [_message_row(dict(message)) for message in feed["messages"]]
    total = len(messages)
    if limit is not None and limit > 0:
        # Dashboard paging reads backwards from the newest page.
        end = total - max(0, int(offset))
        start = max(0, end - int(limit))
        page = messages[start:end] if end > 0 else []
        has_more = start > 0
    else:
        page, has_more = messages, False
    return {
        "session_id": session_id,
        "messages": page,
        "total": total,
        "has_more": has_more,
    }


@router.get("/api/sessions/{session_id}/messages")
async def session_messages(session_id: str, request: Request) -> dict[str, Any]:
    cfg = _require_enabled()
    await _authenticate(request, cfg)
    params = request.query_params
    def _opt_int(name: str) -> int | None:
        raw = params.get(name)
        if raw is None:
            return None
        try:
            return int(raw)
        except ValueError:
            return None
    result = await _session_messages(
        session_id, limit=_opt_int("limit"), offset=_opt_int("offset") or 0
    )
    if result is None:
        raise HTTPException(404, "session not found")
    return result


@router.patch("/api/sessions/{session_id}")
async def patch_session(session_id: str, request: Request) -> dict[str, Any]:
    cfg = _require_enabled()
    _require_same_origin(request)
    principal = await _authenticate(request, cfg)
    try:
        payload = await request.json()
    except Exception:  # noqa: BLE001
        raise HTTPException(400, "request body must be JSON")
    if not isinstance(payload, dict):
        raise HTTPException(400, "request body must be a JSON object")
    updates: dict[str, Any] = {}
    if isinstance(payload.get("title"), str):
        updates["dashboard_title"] = payload["title"].strip()[:200] or None
    if isinstance(payload.get("archived"), bool):
        updates["dashboard_archived"] = payload["archived"]
    if isinstance(payload.get("pinned"), bool):
        updates["dashboard_pinned"] = payload["pinned"]
    if not updates:
        raise HTTPException(400, "nothing to update")
    # Irreversible step under the revocation lock, revalidating first:
    # a revoke-all/logout that landed while this request was in flight
    # (e.g. awaiting the body) must not let the mutation complete.
    async with _revocation_checked(principal) as valid:
        if not valid:
            raise HTTPException(401, "unauthorized")
        updated = await _update_session_meta(session_id, updates)
    if not updated:
        raise HTTPException(404, "session not found")
    record = await _get_session_record(session_id)
    return _redacted(
        {"session": _session_row(record) if record else None}
    )


@router.delete("/api/sessions/{session_id}")
async def delete_session(session_id: str, request: Request) -> dict[str, Any]:
    cfg = _require_enabled()
    _require_same_origin(request)
    principal = await _authenticate(request, cfg)
    record = await _get_session_record(session_id)
    if record is None:
        raise HTTPException(404, "session not found")
    attachments = await db.fetchall(
        "SELECT id, path FROM attachments WHERE conversation_id=?", (session_id,)
    )
    # Irreversible step under the revocation lock, revalidating first:
    # a revoke-all/logout that landed while this request was in flight
    # must not let the delete complete under revoked authority.
    async with _revocation_checked(principal) as valid:
        if not valid:
            raise HTTPException(401, "unauthorized")
        async with db.transaction() as conn:
            await conn.execute(
                "DELETE FROM messages WHERE conversation_id=?", (session_id,)
            )
            await conn.execute(
                "DELETE FROM attachments WHERE conversation_id=?", (session_id,)
            )
            await conn.execute(
                "DELETE FROM conversations WHERE id=?", (session_id,)
            )
        # Attachment files: remove best-effort only inside the workspace
        # root, mirroring DELETE /conversations/{id}.
        try:
            from pathlib import Path

            root = _app().settings.root.resolve()
            for item in attachments:
                try:
                    path = Path(item["path"]).resolve()
                    if path.is_relative_to(root) and path.is_file():
                        path.unlink()
                except (OSError, ValueError):
                    pass
        except Exception:  # noqa: BLE001 - file cleanup is best-effort
            pass
    await _audit(
        "dashboard_compat.session.delete", actor=principal.actor, resource=session_id,
        reason="session deleted from a dashboard client",
    )
    return {"deleted": session_id, "ok": True}


# --------------------------------------------------------------------------
# Bots = profiles. LEO is the default bot; specialists are cosmetic chats
# that still run as LEO (their Bot Chat is a separate conversation).
# --------------------------------------------------------------------------

async def _bot_chat_session(profile: str) -> dict[str, Any] | None:
    rows = await _list_sessions(
        profile=profile, title=BOT_CHAT_TITLE, include_hidden=True, limit=5
    )
    return rows[0] if rows else None


async def _profiles_list() -> dict[str, Any]:
    app = _app()
    default_slot = app.settings.models.default
    slot = app.settings.models.providers.get(default_slot)
    model = str(getattr(slot, "model", "") or default_slot or "")
    provider = str(default_slot or "")
    profiles: list[dict[str, Any]] = []
    canonical = await _bot_chat_session(DEFAULT_PROFILE)
    profiles.append({
        "name": DEFAULT_PROFILE,
        "display_name": "LEO",
        "description": "LEO, your personal agent.",
        "model": model,
        "provider": provider,
        "is_default": True,
        "has_avatar": False,
        "canonical_session": (
            {
                "id": canonical["id"],
                "resolved_id": canonical["id"],
                "last_active": canonical.get("last_active"),
                "preview": canonical.get("preview"),
            }
            if canonical else None
        ),
        "last_session": (
            {"id": canonical["id"], "last_active": canonical.get("last_active")}
            if canonical else None
        ),
        "ui_meta": {},
    })
    try:
        specialists = await app.agent_registry.list()
    except Exception:  # noqa: BLE001 - roster must not fail on specialists
        specialists = []
    for spec in specialists:
        name = str(getattr(spec, "id", "") or "").strip()
        if not name or name == DEFAULT_PROFILE:
            continue
        canonical = await _bot_chat_session(name)
        profiles.append({
            "name": name,
            "display_name": str(getattr(spec, "name", "") or name),
            "description": (
                str(getattr(spec, "purpose", "") or "")
                or "LEO specialist (compat MVP: chats run as LEO)."
            ),
            "model": model,
            "provider": provider,
            "is_default": False,
            "has_avatar": False,
            "canonical_session": (
                {
                    "id": canonical["id"],
                    "resolved_id": canonical["id"],
                    "last_active": canonical.get("last_active"),
                    "preview": canonical.get("preview"),
                }
                if canonical else None
            ),
            "last_session": (
                {"id": canonical["id"], "last_active": canonical.get("last_active")}
                if canonical else None
            ),
            "ui_meta": {},
        })
    # Canonical previews are conversation content: redact like session
    # list/history results, not just live events.
    return _redacted({"profiles": profiles, "bot_mode_protocol": False})


@router.get("/api/profiles")
async def profiles_rest(request: Request) -> dict[str, Any]:
    cfg = _require_enabled()
    await _authenticate(request, cfg)
    return await _profiles_list()


@router.get("/api/profiles/active")
async def profiles_active(request: Request) -> dict[str, Any]:
    """Active-profile probe; LEO's compat surface has one home profile."""
    cfg = _require_enabled()
    await _authenticate(request, cfg)
    return {
        "active": DEFAULT_PROFILE,
        "profile": DEFAULT_PROFILE,
        "name": DEFAULT_PROFILE,
    }


# --------------------------------------------------------------------------
# Approval presentation registry: what the adapter showed is what may resolve
# --------------------------------------------------------------------------

@dataclass
class _PresentedApproval:
    approval_id: str
    session_id: str
    kind: str
    choices: list[str]
    confirm_action: str | None
    proposal_digest: str | None
    include: list[int] | None
    # The device this presentation was shown to; only it may resolve.
    device_id: str = ""
    presented_at: float = field(default_factory=time.monotonic)


# Keyed by (approval_id, device_id): the same card shown to two devices is
# two presentations, and neither device can spend the other's.
_presented_approvals: dict[tuple[str, str], _PresentedApproval] = {}


def _prune_presented_approvals() -> None:
    now = time.monotonic()
    for key, item in tuple(_presented_approvals.items()):
        if now - item.presented_at > PRESENTED_APPROVAL_TTL_SECONDS:
            _presented_approvals.pop(key, None)
    if len(_presented_approvals) > MAX_PRESENTED_APPROVALS:
        oldest = sorted(
            _presented_approvals.items(), key=lambda pair: pair[1].presented_at
        )
        for key, _item in oldest[: len(_presented_approvals) - MAX_PRESENTED_APPROVALS]:
            _presented_approvals.pop(key, None)


def _approval_payload(
    card: Any, *, session_id: str, row: dict[str, Any], principal: Principal
) -> dict[str, Any]:
    """Dashboard-protocol approval shape from the frozen LEO card, full text included.

    The description carries the card title + literal body (every batched
    job), so consent in the client is informed consent, same as the dashboard
    card. The exact binding fields are recorded server-side, bound to the
    presenting device with a TTL; the client only sends back a choice.

    Choice honesty: command cards offer only once/deny through the adapter
    (no session/always grant is minted here, so none is advertised and
    ``allow_permanent`` stays false). Schedule cards keep their real
    session/always choices — those forward to the existing schedule-grant
    logic — and the description spells out what each one grants, so a tap
    on "always" is never silently a different consent than it reads.
    """
    from ..security.approval_cards import is_schedule_kind

    kind = str(card.kind)
    raw_choices = [str(choice) for choice in (card.choices or [])]
    if is_schedule_kind(kind):
        choices = raw_choices or ["once", "deny"]
    else:
        choices = [choice for choice in raw_choices if choice in ("once", "deny")]
        choices = choices or ["once", "deny"]
    if getattr(card, "deny_only", False):
        choices = [choice for choice in choices if choice == "deny"] or ["deny"]
    body = str(card.body or "").strip()
    title = str(card.title or "Approval needed").strip()
    description = f"{title}\n\n{body}" if body else title
    scoped = [choice for choice in choices if choice in ("session", "always")]
    if scoped:
        labels = {
            str(choice): str(label)
            for choice, label in zip(
                raw_choices, getattr(card, "choice_labels", []) or []
            )
        }
        scope_lines = "; ".join(
            f"{choice} = {labels.get(choice, choice)}" for choice in scoped
        )
        description = f"{description}\n\nChoices: {scope_lines}."
    jobs = list(getattr(card, "jobs", []) or [])
    include = list(range(1, len(jobs) + 1)) if jobs else None
    _prune_presented_approvals()
    _presented_approvals[(str(card.approval_id), principal.device_id)] = (
        _PresentedApproval(
            approval_id=str(card.approval_id),
            session_id=session_id,
            kind=kind,
            choices=choices,
            confirm_action=str(row.get("action") or "") or None,
            proposal_digest=getattr(card, "proposal_digest", None),
            include=include,
            device_id=principal.device_id,
        )
    )
    _prune_presented_approvals()
    command = ""
    meta = _meta(row.get("metadata"))
    command = str(meta.get("command") or meta.get("command_preview") or "")
    return {
        "request_id": str(card.approval_id),
        "session_id": session_id,
        "command": command,
        "description": description,
        "choices": choices,
        "allow_permanent": is_schedule_kind(kind) and "always" in choices,
    }


async def _pending_approval_payloads(
    session_id: str, principal: Principal
) -> list[dict[str, Any]]:
    """Pending approvals bound to one session, in dashboard shape.

    Presenting them records a fresh presentation for this device, which
    is what later authorises this device (and only this device) to
    resolve them.
    """
    from ..security.approval_cards import project_cards

    app = _app()
    pending = await app.permissions.pending_approvals()
    by_id = {str(row.get("id")): row for row in pending}
    payloads = []
    for card in project_cards(pending):
        card_session = str(getattr(card, "conversation_id", "") or "")
        if not card_session:
            meta = _meta(by_id.get(str(card.approval_id), {}).get("metadata"))
            card_session = str(
                meta.get("origin_conversation_id")
                or meta.get("conversation_id")
                or meta.get("task_id")
                or ""
            )
        if card_session != session_id:
            continue
        row = by_id.get(str(card.approval_id), {})
        payloads.append(_approval_payload(
            card, session_id=session_id, row=row, principal=principal
        ))
    return payloads


async def _resolve_compat_approval(
    *, session_id: str, request_id: str, choice: str, principal: Principal,
    conn: Any | None = None,
) -> dict[str, Any]:
    """Resolve one presented approval through the digest-bound LEO path.

    Returns the dashboard result shape ``{"resolved": 1|0}``. Raises
    ``_RpcError`` for a choice the card never offered or a card that changed
    since presentation (binding would otherwise be guesswork).
    """
    from .approval_actions import ApprovalActionError, resolve_approval_decision
    from ..security.approval_cards import card_from_row, is_schedule_kind

    _prune_presented_approvals()
    presented_key = (request_id, principal.device_id)
    presented = _presented_approvals.get(presented_key)
    if presented is None:
        if any(key[0] == request_id for key in _presented_approvals):
            raise _RpcError(
                -32602,
                "approval was presented to another device; "
                "reopen the chat on this device and try again",
            )
        raise _RpcError(
            -32602,
            "approval was not presented by the adapter (or the presentation "
            "expired); reopen the chat and try again",
        )
    if presented.session_id != session_id:
        raise _RpcError(-32602, "approval does not belong to this session")
    choice = str(choice or "").strip().lower()
    if choice not in presented.choices:
        raise _RpcError(
            -32602,
            f"choice {choice!r} was not offered on this approval card",
        )
    row = await db.fetchone("SELECT * FROM approvals WHERE id=?", (request_id,))
    if row is None:
        _presented_approvals.pop(presented_key, None)
        return {"resolved": 0}
    row = dict(row)
    if str(row.get("status") or "") != "pending":
        _presented_approvals.pop(presented_key, None)
        return {"resolved": 0}
    # The card the operator saw must still be the card being decided.
    try:
        card = card_from_row(row)
    except ValueError as exc:
        raise _RpcError(-32602, f"approval card is not answerable: {exc}")
    if is_schedule_kind(row.get("kind")):
        if (getattr(card, "proposal_digest", None) or None) != (
            presented.proposal_digest or None
        ):
            raise _RpcError(
                -32602, "approval card changed since it was shown; reopen the chat"
            )
    elif str(row.get("action") or "") != str(presented.confirm_action or ""):
        raise _RpcError(
            -32602, "approval card changed since it was shown; reopen the chat"
        )
    if not is_schedule_kind(row.get("kind")) and choice not in ("once", "deny"):
        # Never silently collapse session/always into approve-once: the
        # adapter mints no such grant for command cards, so it refuses the
        # choice outright and the card stays pending for once/deny.
        raise _RpcError(
            -32602,
            f"choice {choice!r} is not available through the adapter for "
            "this approval; approve once or deny",
        )
    # Irreversible step, under the revocation lock: revalidate (and
    # check the socket is still open) immediately before resolving, so a
    # revoke-all/logout that landed while this RPC was in flight wins
    # instead of the approval resolving anyway. Revocation takes the
    # same lock, so it cannot slip between the check and the resolve.
    async with _revocation_guard():
        if (conn is not None and conn.closed) or not (
            await _principal_still_valid(principal)
        ):
            raise _RpcError(
                -32001, "session revoked or expired; approval not resolved"
            )
        try:
            if is_schedule_kind(row.get("kind")):
                await resolve_approval_decision(
                    _app(),
                    request_id,
                    principal=principal.actor,
                    choice=choice,
                    confirm_proposal_digest=presented.proposal_digest,
                    include=presented.include if choice != "deny" else None,
                )
            else:
                await resolve_approval_decision(
                    _app(),
                    request_id,
                    principal=principal.actor,
                    approved=choice != "deny",
                    confirm_action=presented.confirm_action,
                )
        except ApprovalActionError as exc:
            if exc.status in (404, 409):
                _presented_approvals.pop(presented_key, None)
                return {"resolved": 0, "detail": str(exc.detail)}
            raise _RpcError(-32602, str(exc.detail))
        _presented_approvals.pop(presented_key, None)
    await _audit(
        "dashboard_compat.approval.resolve", actor=principal.actor, resource=request_id,
        reason=f"choice={choice}",
        metadata={"session_id": session_id, "device_id": principal.device_id},
    )
    return {"resolved": 1}


class _RpcError(Exception):
    def __init__(self, code: int, message: str) -> None:
        super().__init__(message)
        self.code = int(code)
        self.message = str(message)


class _AuthRevoked(Exception):
    """The principal behind a live socket/turn no longer validates."""


# --------------------------------------------------------------------------
# WebSocket connection: JSON-RPC dispatch, events, server requests, turns
# --------------------------------------------------------------------------

class _Connection:
    def __init__(self, websocket: WebSocket, principal: Principal) -> None:
        self.ws = websocket
        self.principal = principal
        self.server_requests = False
        self.busy_mode = "steer"
        self.turns: dict[str, asyncio.Task] = {}
        self._send_lock = asyncio.Lock()
        self._pending: dict[str, asyncio.Future] = {}
        self._pending_kind: dict[str, str] = {}
        self.staged: dict[str, list[str]] = {}
        self.closed = False

    async def send(self, frame: dict[str, Any]) -> None:
        if self.closed:
            return
        async with self._send_lock:
            try:
                await self.ws.send_text(
                    json.dumps(frame, ensure_ascii=False, default=str)
                )
            except Exception:  # noqa: BLE001 - a dead socket ends the handler
                self.closed = True

    async def event(
        self, event_type: str, session_id: str, payload: dict[str, Any] | None = None
    ) -> None:
        # Compat principals are not the api-token: live stream payloads get
        # the same preview-credential redaction as history reads and the
        # SSE path. Approval presentation is exempt — consent needs the
        # exact card text the operator is deciding on.
        body = payload or {}
        if event_type != "approval.request":
            body = _redacted(body)
        await self.send({
            "jsonrpc": "2.0",
            "method": "event",
            "params": {
                "type": event_type,
                "session_id": session_id,
                "payload": body,
            },
        })

    async def server_request(
        self, method: str, params: dict[str, Any]
    ) -> tuple[str, asyncio.Future]:
        request_id = f"srq-{secrets.token_hex(8)}"
        future: asyncio.Future = asyncio.get_running_loop().create_future()
        self._pending[request_id] = future
        self._pending_kind[request_id] = method
        await self.send({
            "jsonrpc": "2.0",
            "id": request_id,
            "method": method,
            # Approval cards stay exact for consent; clarify/secret prompts
            # are redacted like every other outbound payload.
            "params": params if method == "approval" else _redacted(params),
        })
        return request_id, future

    def settle_server_request(self, request_id: str, frame: dict[str, Any]) -> bool:
        future = self._pending.pop(request_id, None)
        self._pending_kind.pop(request_id, None)
        if future is None or future.done():
            return False
        if isinstance(frame.get("error"), dict):
            future.set_result({"__error__": frame["error"]})
        else:
            result = frame.get("result")
            future.set_result(result if isinstance(result, dict) else {})
        return True

    async def withdraw(self, request_id: str, session_id: str, method: str,
                       reason: str = "resolved") -> None:
        self._pending.pop(request_id, None)
        self._pending_kind.pop(request_id, None)
        await self.event("request.cancel", session_id, {
            "id": request_id, "method": method, "reason": reason,
        })

    def close(self, *, exclude_current_task: bool = False) -> None:
        self.closed = True
        for future in list(self._pending.values()):
            if not future.done():
                future.set_result({"__error__": {"code": -32000,
                                                  "message": "connection closed"}})
        self._pending.clear()
        self._pending_kind.clear()
        current = asyncio.current_task() if exclude_current_task else None
        for task in list(self.turns.values()):
            if task is not current:
                task.cancel()


async def _present_approval(
    conn: _Connection, session_id: str, approval_id: str
) -> None:
    """Show one pending approval as a server request (or legacy event)."""
    from ..security.approval_cards import card_from_row

    row = await db.fetchone("SELECT * FROM approvals WHERE id=?", (approval_id,))
    if row is None:
        return
    row = dict(row)
    try:
        card = card_from_row(row)
    except ValueError:
        _LOG.warning("dashboard compat: approval %s has no presentable card",
                     approval_id)
        return
    payload = _approval_payload(
        card, session_id=session_id, row=row, principal=conn.principal
    )
    if conn.server_requests:
        request_id, _future = await conn.server_request("approval", payload)
        # Approval answers arrive via approval.respond, never a response
        # frame; the future only tracks withdrawal bookkeeping.
        conn._pending.pop(request_id, None)
        conn._pending_kind.pop(request_id, None)
    else:
        await conn.event("approval.request", session_id, payload)


def _turn_context(
    conn: _Connection, session_id: str, message: str
) -> TurnContext:
    # surface="web" is LEO's card-capable dashboard surface (can present and
    # wait for approval cards, full text); the channel/origin name the real
    # transport so audit and routing stay truthful.
    return TurnContext(
        principal=conn.principal.actor,
        channel="dashboard",
        conversation_id=session_id,
        surface="web",
        capabilities=surface_capabilities("web"),
        origin=f"dashboard:{conn.principal.device_id}",
        source="api",
        user_request=message,
    )


async def _run_turn(
    conn: _Connection,
    session_id: str,
    message: str,
    attachment_ids: list[str],
) -> None:
    """One LEO turn, translated into dashboard stream events."""
    from ..security.protected_input import (
        MAX_SECRET_CHARS,
        ProtectedInputCancelled,
        ProtectedInputUnavailable,
        SecretValue,
        reset_protected_requester,
        set_protected_requester,
    )
    from ..tools.operator_request_tools import (
        REQUEST_TIMEOUT_SECONDS,
        OperatorRequestUnavailable,
        reset_operator_requester,
        set_operator_requester,
    )

    app = _app()
    started = False
    completed = False
    streamed_text = False

    async def clarify_requester(*, question: str, options: list[str]) -> str:
        params = {
            "session_id": session_id,
            "question": str(question)[:2000],
            "choices": [str(option) for option in (options or [])][:10],
        }
        if conn.server_requests:
            request_id, future = await conn.server_request("clarify", params)
        else:
            request_id = f"srq-{secrets.token_hex(8)}"
            future = asyncio.get_running_loop().create_future()
            conn._pending[request_id] = future
            conn._pending_kind[request_id] = "clarify"
            await conn.event("clarify.request", session_id, {
                "request_id": request_id, **params,
            })
        try:
            result = await asyncio.wait_for(future, timeout=REQUEST_TIMEOUT_SECONDS)
        except asyncio.TimeoutError:
            await conn.withdraw(request_id, session_id, "clarify", reason="timeout")
            return ""
        except asyncio.CancelledError:
            await conn.withdraw(request_id, session_id, "clarify", reason="cancelled")
            raise
        conn._pending.pop(request_id, None)
        conn._pending_kind.pop(request_id, None)
        if not isinstance(result, dict) or "__error__" in result:
            return ""
        return str(result.get("answer") or "")[:4000]

    async def secret_requester(*, prompt: str, purpose: str = "secret") -> Any:
        if not conn.server_requests:
            raise ProtectedInputUnavailable(
                "this client cannot present protected prompts"
            )
        request_id, future = await conn.server_request("secret", {
            "session_id": session_id,
            "prompt": str(prompt)[:500],
            "env_var": "",
            "purpose": str(purpose)[:40],
        })
        try:
            result = await asyncio.wait_for(future, timeout=REQUEST_TIMEOUT_SECONDS)
        except asyncio.TimeoutError as exc:
            await conn.withdraw(request_id, session_id, "secret", reason="timeout")
            raise ProtectedInputCancelled("the protected prompt timed out") from exc
        except asyncio.CancelledError:
            await conn.withdraw(request_id, session_id, "secret", reason="cancelled")
            raise
        conn._pending.pop(request_id, None)
        conn._pending_kind.pop(request_id, None)
        value = ""
        if isinstance(result, dict) and "__error__" not in result:
            value = str(result.get("value") or "")
        if not value:
            raise ProtectedInputCancelled("the owner declined the protected prompt")
        if len(value) > MAX_SECRET_CHARS:
            raise ProtectedInputCancelled("the protected answer is too long")
        return SecretValue(value)

    requester_token = set_operator_requester(clarify_requester)
    protected_token = set_protected_requester(secret_requester)
    last_auth_check = 0.0
    auth_revoked = False
    turn_task = asyncio.current_task()

    async def _auth_watchdog() -> None:
        # Event-driven revalidation only fires when the stream yields;
        # a long silent tool call would run to completion after a
        # disable/rotation/expiry. Poll instead and cancel the turn.
        nonlocal auth_revoked
        while True:
            await asyncio.sleep(TURN_AUTH_WATCHDOG_SECONDS)
            try:
                valid = not conn.closed and await _principal_still_valid(
                    conn.principal
                )
            except Exception:  # noqa: BLE001 - retry next interval
                continue
            if not valid:
                auth_revoked = True
                if turn_task is not None:
                    turn_task.cancel()
                return

    watchdog = asyncio.create_task(_auth_watchdog())
    try:
        attachments = [{"id": item} for item in attachment_ids]
        async for event in app.ask_stream(
            message,
            "dashboard",
            None,
            session_id,
            attachments,
            turn=_turn_context(conn, session_id, message),
        ):
            # A revoked/rotated/disabled principal must not keep a live
            # turn running tool calls. Revoke-all/logout already close the
            # socket and cancel this task; this throttled re-check covers
            # config-side cuts (disable, rotation, expiry) mid-turn.
            now = time.monotonic()
            if now - last_auth_check >= 2.0:
                last_auth_check = now
                if conn.closed or not await _principal_still_valid(
                    conn.principal
                ):
                    raise _AuthRevoked
            kind = str(event.get("type") or "")
            if kind == "run.started":
                if not started:
                    started = True
                    await conn.event("session.busy", session_id, {"busy": True})
                    await conn.event("message.start", session_id, {})
            elif kind == "status":
                status = str(event.get("status") or "")
                if status:
                    await conn.event("status.update", session_id, {
                        "kind": status, "text": status,
                    })
            elif kind == "thinking.delta":
                text = str(event.get("delta") or "")
                if text:
                    await conn.event("reasoning.delta", session_id, {"text": text})
            elif kind == "message.delta":
                text = str(event.get("delta") or "")
                if text:
                    streamed_text = True
                    await conn.event("message.delta", session_id, {"text": text})
            elif kind == "assistant.message":
                text = str(event.get("content") or "")
                if text and not streamed_text:
                    streamed_text = True
                    await conn.event("message.delta", session_id, {"text": text})
            elif kind == "tool.started":
                await conn.event("tool.start", session_id, {
                    "tool_id": str(event.get("tool_call_id") or ""),
                    "tool_call_id": str(event.get("tool_call_id") or ""),
                    "name": str(event.get("name") or "tool"),
                    "args_text": str(event.get("arguments") or ""),
                })
            elif kind == "tool.finished":
                await conn.event("tool.complete", session_id, {
                    "tool_id": str(event.get("tool_call_id") or ""),
                    "tool_call_id": str(event.get("tool_call_id") or ""),
                    "name": str(event.get("name") or "tool"),
                    "output": str(event.get("result") or "")[:8000],
                    "is_error": bool(event.get("is_error")),
                })
            elif kind == "approval.required":
                approval_id = str(event.get("approval_id") or "")
                if approval_id:
                    await _present_approval(conn, session_id, approval_id)
            elif kind in {"compaction.notice", "compaction.progress"}:
                text = str(event.get("message") or event.get("content") or "")
                if text:
                    await conn.event("status.update", session_id, {
                        "kind": "compaction", "text": text[:500],
                    })
            elif kind == "command.progress":
                text = str(event.get("message") or "")
                if text:
                    await conn.event("status.update", session_id, {
                        "kind": "command", "text": text[:500],
                    })
            elif kind == "message.finished":
                completed = True
                status = str(event.get("status") or "completed")
                if status == "cancelled":
                    await conn.event("message.interrupted", session_id, {})
                await conn.event("message.complete", session_id, {
                    "content": str(event.get("content") or ""),
                    "status": status,
                    "model": str(event.get("model") or ""),
                    "provider": str(event.get("provider") or ""),
                })
            elif kind == "error":
                completed = True
                await conn.event("error", session_id, {
                    "message": str(event.get("message") or "LEO reported an error."),
                    "code": str(event.get("code") or ""),
                })
                await conn.event("message.complete", session_id, {
                    "content": "",
                    "status": "error",
                })
            elif kind == "run.finished":
                status = str(event.get("status") or "")
                if status == "cancelled" and not completed:
                    await conn.event("message.interrupted", session_id, {})
                    await conn.event("message.complete", session_id, {
                        "content": "", "status": "cancelled",
                    })
                    completed = True
                await conn.event("session.busy", session_id, {"busy": False})
                await conn.event("sessions.changed", "", {})
    except _AuthRevoked:
        # Authority was cut mid-turn: stop streaming, close the socket,
        # and let the async-for teardown cancel the underlying turn.
        _live_connections.discard(conn)
        conn.close(exclude_current_task=True)
        with contextlib.suppress(Exception):
            await conn.ws.close(code=4401)
    except asyncio.CancelledError:
        if auth_revoked:
            # Watchdog cut: same teardown as _AuthRevoked, not a
            # client-visible interrupt.
            _live_connections.discard(conn)
            conn.close(exclude_current_task=True)
            with contextlib.suppress(Exception):
                await conn.ws.close(code=4401)
            return
        # Disconnect or shutdown: LEO's MVP contract cancels the turn; the
        # durable transcript keeps whatever landed.
        with contextlib.suppress(Exception):
            await conn.event("message.interrupted", session_id, {})
        raise
    except Exception as exc:  # noqa: BLE001 - report, never crash the socket
        _LOG.exception("dashboard compat turn failed for session %s", session_id)
        await conn.event("error", session_id, {
            "message": f"LEO turn failed ({type(exc).__name__}).",
        })
        await conn.event("message.complete", session_id, {
            "content": "", "status": "error",
        })
        await conn.event("session.busy", session_id, {"busy": False})
    finally:
        watchdog.cancel()
        reset_operator_requester(requester_token)
        reset_protected_requester(protected_token)
        conn.turns.pop(session_id, None)


def _param_str(params: dict[str, Any], *names: str) -> str:
    for name in names:
        value = params.get(name)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ""


async def _create_session(conn: _Connection, params: dict[str, Any]) -> dict[str, Any]:
    profile = _param_str(params, "profile") or DEFAULT_PROFILE
    title = _param_str(params, "title")[:200]
    hidden = bool(params.get("hidden"))
    if title == BOT_CHAT_TITLE:
        existing = await _bot_chat_session(profile)
        if existing is not None:
            return {
                "session_id": existing["id"],
                "stored_session_id": existing["id"],
                "profile": profile,
                "title": BOT_CHAT_TITLE,
            }
    session_id = new_id("conv")
    meta: dict[str, Any] = {"dashboard_profile": profile}
    if title:
        meta["dashboard_title"] = title
    if hidden:
        meta["dashboard_hidden"] = True
    # Session mutation under the revocation lock, revalidating first,
    # so a revocation that landed in flight does not leave a new
    # session behind under dead authority.
    async with _revocation_checked(conn.principal, conn) as valid:
        if not valid:
            raise _RpcError(-32001, "session revoked or expired")
        await db.execute(
            "INSERT INTO conversations(id,channel,subject,created_at,updated_at,metadata) "
            "VALUES(?,?,?,?,?,?)",
            (session_id, "dashboard", None, utcnow(), utcnow(),
             json.dumps(meta, ensure_ascii=False)),
        )
    await conn.event("sessions.changed", "", {})
    return {
        "session_id": session_id,
        "stored_session_id": session_id,
        "profile": profile,
        "title": title,
    }


async def _resume_session(
    params: dict[str, Any], principal: Principal
) -> dict[str, Any]:
    session_id = _param_str(params, "session_id", "id")
    if not session_id:
        raise _RpcError(-32602, "session_id is required")
    record = await _get_session_record(session_id)
    if record is None:
        raise _RpcError(4001, "session not found")
    session = _session_row(record)
    messages: list[dict[str, Any]] = []
    if not params.get("omit_messages"):
        result = await _session_messages(session_id, limit=500)
        messages = (result or {}).get("messages", [])
    pending = await _pending_approval_payloads(session_id, principal)
    open_requests = [
        {
            "id": f"srq-{secrets.token_hex(8)}",
            "method": "approval",
            "params": payload,
        }
        for payload in pending
    ]
    running = session_id in _active_sessions()
    # Title is conversation content (often the first user message):
    # redact it like session list/history. Pending-approval payloads
    # below stay exact — consent needs the real card text.
    title = _redacted(session["title"])
    return {
        "session_id": session_id,
        "stored_session_id": session_id,
        "profile": session["profile"],
        "title": title,
        "messages": messages,
        "running": running,
        "status": "running" if running else "idle",
        "info": {
            "title": title,
            "profile": session["profile"],
            "running": running,
            "status": "running" if running else "idle",
            "model": session.get("model") or "",
            "message_count": session["message_count"],
        },
        "pending_approval": pending[0] if pending else None,
        "open_requests": open_requests,
    }


# Sessions with a live adapter turn, across connections (resume liveness).
_live_turn_sessions: set[str] = set()


def _active_sessions() -> set[str]:
    return set(_live_turn_sessions)


async def _enqueue_checked(
    conn: _Connection, session_id: str, message: str, kind: str
) -> str:
    """Enqueue a steer/follow-up only if authority still holds.

    Under the revocation lock, revalidating immediately before the
    durable enqueue: a revoke-all/logout that landed while the submit
    was in flight (e.g. waiting out a busy-interrupt) must not leave a
    follow-up behind that runs later under revoked authority.
    """
    from ..gateway.steer import enqueue_steer

    async with _revocation_guard():
        if conn.closed or not await _principal_still_valid(conn.principal):
            raise _RpcError(
                -32001, "session revoked or expired; message not queued"
            )
        return await enqueue_steer(
            session_id, message,
            metadata={"source": "dashboard", "kind": kind,
                      "principal": conn.principal.actor},
        )


async def _submit_prompt(
    conn: _Connection, params: dict[str, Any]
) -> dict[str, Any]:
    session_id = _param_str(params, "session_id", "id")
    text = params.get("text")
    if not isinstance(text, str):
        text = params.get("message") if isinstance(params.get("message"), str) else ""
    text = str(text or "")
    if not session_id:
        raise _RpcError(-32602, "session_id is required")
    if len(text) > MAX_MESSAGE_CHARS:
        raise _RpcError(-32602, "message is too long")
    record = await _get_session_record(session_id)
    if record is None:
        # A create the client believes in but LEO never stored (lazy row):
        # materialize it rather than losing the user's first message.
        profile = _param_str(params, "profile") or DEFAULT_PROFILE
        async with _revocation_checked(conn.principal, conn) as valid:
            if not valid:
                raise _RpcError(-32001, "session revoked or expired")
            await db.execute(
                "INSERT OR IGNORE INTO conversations"
                "(id,channel,subject,created_at,updated_at,metadata) VALUES(?,?,?,?,?,?)",
                (session_id, "dashboard", None, utcnow(), utcnow(),
                 json.dumps({"dashboard_profile": profile})),
            )
    # Staged attachments ride the next prompt; @file: reference lines the
    # client prepends are addressing, not the user's words. Peek only:
    # they are consumed once a turn actually starts, so a queued follow-up
    # or a refused submit never silently drops an upload.
    # Client quirk (Conduit, first tested client): "@file:" reference lines.
    attachment_ids = list(conn.staged.get(session_id, []))
    lines = [
        line for line in text.splitlines()
        if not line.strip().startswith("@file:")
    ]
    message = "\n".join(lines).strip()
    if not message and not attachment_ids:
        raise _RpcError(-32602, "empty message")
    if session_id in _live_turn_sessions:
        # Busy: honour the connection's busy mode instead of always
        # queueing. steer = correction the running turn claims at its next
        # model boundary; queue = durable follow-up handled after it;
        # interrupt = stop the running turn, then run this prompt as a
        # fresh turn. Never a second concurrent turn on one session.
        from ..gateway.steer import KIND_FOLLOWUP, KIND_STEER

        mode = conn.busy_mode if conn.busy_mode in BUSY_MODES else "steer"
        if mode == "interrupt":
            await _app().request_turn_stop(
                session_id, requested_by="dashboard:busy-interrupt"
            )
            deadline = time.monotonic() + BUSY_INTERRUPT_WAIT_SECONDS
            while (
                session_id in _live_turn_sessions
                and not conn.closed
                and time.monotonic() < deadline
            ):
                await asyncio.sleep(0.05)
            if conn.closed:
                # Revoked/disconnected during the wait: do not enqueue a
                # durable follow-up under dead authority.
                raise _RpcError(
                    -32001, "session revoked or expired; message not queued"
                )
            if session_id not in _live_turn_sessions:
                pass  # fall through and start this prompt as a fresh turn
            else:
                # The old turn did not stop in time: keep the message as a
                # durable follow-up rather than losing it. Attachments stay
                # staged for the next real prompt.
                try:
                    await _enqueue_checked(
                        conn, session_id, message, KIND_FOLLOWUP
                    )
                except ValueError as exc:
                    raise _RpcError(-32602, str(exc))
                return {"status": "queued", "session_id": session_id,
                        "busy_mode": mode, "interrupted": True}
        else:
            kind = KIND_STEER if mode == "steer" else KIND_FOLLOWUP
            # Attachments cannot ride a steer row; they stay staged for
            # the next real prompt instead of being dropped.
            try:
                await _enqueue_checked(conn, session_id, message, kind)
            except ValueError as exc:
                raise _RpcError(
                    -32602,
                    f"message cannot be queued while busy ({exc}); "
                    "wait for the turn to finish and resend",
                )
            return {"status": "queued", "session_id": session_id,
                    "busy_mode": mode}
    if session_id in _live_turn_sessions:
        # Another connection claimed it while this submit was in flight
        # (e.g. during a busy-interrupt wait): queue, never double-start.
        from ..gateway.steer import KIND_FOLLOWUP

        try:
            await _enqueue_checked(conn, session_id, message, KIND_FOLLOWUP)
        except ValueError as exc:
            raise _RpcError(-32602, str(exc))
        return {"status": "queued", "session_id": session_id}
    # Claim synchronously, before any await, so two concurrent submits for
    # one session cannot both pass the busy check.
    _live_turn_sessions.add(session_id)
    app = _app()
    from ..agents.profile import AgentPausedError

    if conn.closed:
        _live_turn_sessions.discard(session_id)
        raise _RpcError(-32001, "session revoked or expired")
    try:
        await app.admit_turn(message)
    except AgentPausedError as exc:
        _live_turn_sessions.discard(session_id)
        raise _RpcError(409, str(exc))
    except BaseException:
        _live_turn_sessions.discard(session_id)
        raise
    # Irreversible step, under the revocation lock: revalidate
    # immediately before creating the turn task, so a revoke-all/logout
    # that landed during admit_turn does not leave a turn running on a
    # closed connection. If revocation wins the lock after this, the
    # task exists in conn.turns and conn.close() cancels it.
    async with _revocation_guard():
        if conn.closed or not await _principal_still_valid(conn.principal):
            _live_turn_sessions.discard(session_id)
            raise _RpcError(-32001, "session revoked or expired")
        # The turn is really starting: consume the staged attachments
        # peeked above (only those; anything staged since stays).
        staged = conn.staged.get(session_id, [])
        conn.staged[session_id] = staged[len(attachment_ids):]

        async def _guarded() -> None:
            try:
                await _run_turn(conn, session_id, message, attachment_ids)
            finally:
                _live_turn_sessions.discard(session_id)

        task = asyncio.create_task(_guarded())
        conn.turns[session_id] = task
    return {"status": "streaming", "session_id": session_id}


async def _attach_bytes(
    conn: _Connection, params: dict[str, Any], *, kind: str
) -> dict[str, Any]:
    session_id = _param_str(params, "session_id", "id")
    if not session_id:
        raise _RpcError(-32602, "session_id is required")
    if kind == "file":
        data_url = str(params.get("data_url") or "")
        name = _param_str(params, "name", "filename") or "attachment"
        match = re.match(r"data:([^;,]+);base64,(.*)$", data_url, re.DOTALL)
        if not match:
            raise _RpcError(-32602, "data_url must be a base64 data URL")
        mime, encoded = match.group(1), match.group(2)
    else:
        encoded = str(params.get("content_base64") or "")
        name = _param_str(params, "filename", "name") or "image"
        mime = _param_str(params, "mime") or _mime_for_name(name)
    if not encoded:
        raise _RpcError(-32602, "attachment bytes are required")
    from ..integrations.attachments import AttachmentError

    try:
        record = await _app().attachments.save(name, mime, encoded, session_id)
    except AttachmentError as exc:
        raise _RpcError(-32602, str(exc))
    conn.staged.setdefault(session_id, []).append(str(record["id"]))
    result: dict[str, Any] = {
        "path": str(record["id"]),
        "mime": str(record.get("mime") or mime),
        "name": name,
    }
    if kind == "file":
        result["ref_text"] = f"@file:{name}"
        result["ref_path"] = str(record["id"])
    return result


def _mime_for_name(name: str) -> str:
    lower = name.lower()
    for suffix, mime in (
        (".png", "image/png"), (".jpg", "image/jpeg"), (".jpeg", "image/jpeg"),
        (".gif", "image/gif"), (".webp", "image/webp"), (".pdf", "application/pdf"),
        (".txt", "text/plain"), (".md", "text/markdown"),
    ):
        if lower.endswith(suffix):
            return mime
    return "application/octet-stream"


async def _commands_catalog() -> dict[str, Any]:
    app = _app()
    await app.initialize()
    entries = app.commands.catalog(principal="chat", surface="chat")
    categories: dict[str, list[list[str]]] = {}
    canon: dict[str, str] = {}
    for entry in entries:
        if not entry.get("allowed_for_caller", True):
            continue
        name = str(entry.get("name") or "").strip()
        if not name:
            continue
        category = str(entry.get("category") or "LEO").strip() or "LEO"
        help_text = str(entry.get("help") or "").strip()
        hint = str(entry.get("args_hint") or "").strip()
        description = f"{help_text} ({hint})" if hint and help_text else help_text
        categories.setdefault(category, []).append([name, description])
        for alias in entry.get("aliases") or []:
            alias = str(alias).strip()
            if alias and alias != name:
                canon[alias] = name
    return {
        "categories": [
            {"name": name, "pairs": pairs}
            for name, pairs in sorted(categories.items())
        ],
        "pairs": [],
        "canon": canon,
    }


async def _slash_exec(
    conn: _Connection, params: dict[str, Any]
) -> dict[str, Any]:
    session_id = _param_str(params, "session_id", "id")
    command = str(params.get("command") or "").strip().lstrip("/")
    if not command:
        raise _RpcError(-32602, "command is required")
    if command.split()[0].lower() in {"yolo", "approvals"} and (
        "off" in command.lower() or "yolo" in command.lower()
    ):
        # Never let the adapter weaken approval policy.
        return {
            "type": "exec",
            "output": "Approval bypass is not available through dashboard compatibility.",
        }
    app = _app()
    await app.initialize()
    # Dispatch is the irreversible step (commands mutate), but it can
    # run long, so the revocation lock is not held across it (that
    # would block revoke-all behind an in-flight command). Instead:
    # revalidate under the guard immediately before dispatch, then a
    # watchdog cancels the dispatch if authority is cut while it runs,
    # mirroring the mid-turn watchdog.
    async with _revocation_checked(conn.principal, conn) as valid:
        if not valid:
            raise _RpcError(
                -32001, "session revoked or expired; command not run"
            )
    dispatch_task = asyncio.create_task(app.commands.dispatch(
        "/" + command,
        app=app,
        principal="chat",
        surface="chat",
        channel="dashboard",
        conversation_id=session_id or None,
    ))
    try:
        while not dispatch_task.done():
            done, _ = await asyncio.wait(
                {dispatch_task}, timeout=TURN_AUTH_WATCHDOG_SECONDS
            )
            if done:
                break
            if conn.closed or not await _principal_still_valid(conn.principal):
                dispatch_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await dispatch_task
                raise _RpcError(
                    -32001, "session revoked or expired; command stopped"
                )
        result = dispatch_task.result()
    except asyncio.CancelledError:
        dispatch_task.cancel()
        raise
    output = str(getattr(result, "message", "") or "")
    # Command output is content like any other RPC result: redact it.
    return _redacted({"type": "exec", "output": output})


async def _model_options() -> dict[str, Any]:
    app = _app()
    providers = []
    for name, slot in sorted(app.settings.models.providers.items()):
        if not getattr(slot, "enabled", True):
            continue
        providers.append({
            "name": name,
            "provider": name,
            "model": str(getattr(slot, "model", "") or ""),
            "models": [str(getattr(slot, "model", "") or name)],
            "is_default": name == app.settings.models.default,
        })
    return {
        "providers": providers,
        "default_provider": app.settings.models.default,
        "model": str(
            getattr(
                app.settings.models.providers.get(app.settings.models.default),
                "model", "",
            ) or ""
        ),
    }


async def _dispatch_rpc(
    conn: _Connection, method: str, params: dict[str, Any]
) -> Any:
    """One JSON-RPC method. Unknown params are ignored, never refused."""
    if method == "client.capabilities":
        conn.server_requests = bool(params.get("server_requests"))
        return {"ok": True, "server_requests": conn.server_requests,
                "declines_not_shown": False}
    if method in ("gateway.ping", "ping"):
        return {"pong": True}
    if method == "profiles.list":
        return await _profiles_list()
    if method == "session.list":
        title = _param_str(params, "title") or None
        sessions = await _list_sessions(
            profile=_param_str(params, "profile") or None,
            limit=int(params.get("limit") or 200)
            if str(params.get("limit") or "").isdigit() else 200,
            title=title,
            include_hidden=bool(params.get("include_hidden")),
        )
        return {"sessions": _redacted(sessions)}
    if method == "session.create":
        return await _create_session(conn, params)
    if method == "session.resume":
        return await _resume_session(params, conn.principal)
    if method == "session.title":
        session_id = _param_str(params, "session_id", "id")
        if not session_id:
            raise _RpcError(-32602, "session_id is required")
        title = params.get("title")
        if isinstance(title, str) and title.strip():
            async with _revocation_checked(conn.principal, conn) as valid:
                if not valid:
                    raise _RpcError(-32001, "session revoked or expired")
                updated = await _update_session_meta(
                    session_id, {"dashboard_title": title.strip()[:200]}
                )
            if not updated:
                raise _RpcError(4001, "session not found")
            await conn.event("sessions.changed", "", {})
            return {"session_id": session_id, "title": title.strip()[:200]}
        record = await _get_session_record(session_id)
        if record is None:
            raise _RpcError(4001, "session not found")
        return {"session_id": session_id,
                "title": _redacted(_session_row(record)["title"])}
    if method == "session.info":
        session_id = _param_str(params, "session_id", "id")
        record = await _get_session_record(session_id) if session_id else None
        if record is None:
            raise _RpcError(4001, "session not found")
        session = _session_row(record)
        running = session_id in _active_sessions()
        return {
            "session_id": session_id, "title": _redacted(session["title"]),
            "running": running,
            "info": {"title": _redacted(session["title"]),
                     "running": running,
                     "status": "running" if running else "idle"},
        }
    if method == "session.active_list":
        return {"sessions": [
            {"session_id": sid, "running": True}
            for sid in sorted(_active_sessions())
        ]}
    if method == "prompt.submit":
        return await _submit_prompt(conn, params)
    if method == "session.interrupt":
        session_id = _param_str(params, "session_id", "id")
        if not session_id:
            raise _RpcError(-32602, "session_id is required")
        stopping = await _app().request_turn_stop(
            session_id, requested_by="dashboard:interrupt"
        )
        return {"status": "interrupted" if stopping else "idle",
                "session_id": session_id}
    if method in ("session.steer", "session.redirect"):
        session_id = _param_str(params, "session_id", "id")
        text = str(params.get("text") or "").strip()
        if not session_id or not text:
            raise _RpcError(-32602, "session_id and text are required")
        from ..gateway.steer import KIND_STEER

        try:
            steer_id = await _enqueue_checked(
                conn, session_id, text, KIND_STEER
            )
        except ValueError as exc:
            raise _RpcError(-32602, str(exc))
        return {"status": "steered", "steer_id": steer_id,
                "session_id": session_id}
    if method == "approval.respond":
        session_id = _param_str(params, "session_id", "id")
        request_id = _param_str(params, "request_id", "prompt_id")
        choice = str(params.get("choice") or "")
        if not request_id:
            # Legacy id-less card: only unambiguous when exactly one approval
            # is pending for the session.
            pending = await _pending_approval_payloads(
                session_id, conn.principal
            )
            if len(pending) != 1:
                return {"resolved": 0}
            request_id = str(pending[0]["request_id"])
        result = await _resolve_compat_approval(
            session_id=session_id, request_id=request_id, choice=choice,
            principal=conn.principal, conn=conn,
        )
        await conn.event("sessions.changed", "", {})
        return result
    if method == "approval.pending":
        session_id = _param_str(params, "session_id", "id")
        return {"approvals": await _pending_approval_payloads(
            session_id, conn.principal
        )}
    if method == "clarify.respond":
        request_id = _param_str(params, "request_id", "prompt_id", "id")
        answer = str(params.get("answer") or "")
        if conn.closed:
            return {"status": "expired", "remaining": []}
        settled = conn.settle_server_request(
            request_id, {"result": {"answer": answer}}
        )
        return {"status": "resolved" if settled else "expired",
                "remaining": []}
    if method == "commands.catalog":
        return await _commands_catalog()
    if method == "slash.exec":
        return await _slash_exec(conn, params)
    if method == "model.options":
        return await _model_options()
    if method == "image.attach_bytes":
        return await _attach_bytes(conn, params, kind="image")
    if method == "file.attach":
        return await _attach_bytes(conn, params, kind="file")
    if method == "image.detach":
        session_id = _param_str(params, "session_id", "id")
        path = _param_str(params, "path")
        staged = conn.staged.get(session_id, [])
        if path in staged:
            staged.remove(path)
        return {"ok": True}
    if method == "config.get":
        key = _param_str(params, "key")
        if key == "busy":
            return {"key": key, "value": conn.busy_mode}
        if key == "approvals.mode":
            mode = getattr(_app().settings.security, "approval_mode", "smart")
            return {"key": key, "value": str(mode)}
        raise _RpcError(-32601, f"unknown method: config.get {key}")
    if method == "config.set":
        key = _param_str(params, "key")
        value = str(params.get("value") or "")
        if key == "busy":
            # Client quirk (Conduit, first tested client): "status" is
            # its probe word — report the mode, don't change it.
            # Real modes are honoured by prompt.submit; anything else is
            # refused honestly instead of silently becoming "steer".
            mode = value.strip().lower()
            if mode == "status":
                return {"key": key, "value": conn.busy_mode}
            if mode not in BUSY_MODES:
                raise _RpcError(
                    -32602,
                    "busy mode must be one of: " + ", ".join(BUSY_MODES),
                )
            conn.busy_mode = mode
            return {"key": key, "value": conn.busy_mode}
        if key in ("yolo", "approvals.mode"):
            # The adapter never weakens approval policy.
            raise _RpcError(
                -32602, "approval policy cannot be changed through the adapter"
            )
        raise _RpcError(-32601, f"unknown method: config.set {key}")
    raise _RpcError(-32601, f"unknown method: {method}")


@router.websocket("/api/ws")
async def dashboard_ws(websocket: WebSocket) -> None:
    cfg = resolve_config()
    if not cfg.configured:
        await websocket.close(code=4404)
        return
    principal = _consume_ws_ticket(websocket.query_params.get("ticket"))
    if principal is not None and not await _principal_still_valid(
        principal, cfg
    ):
        # Minted before a revocation/rotation/disable: the snapshot on the
        # ticket is not authority by itself.
        principal = None
    if principal is None:
        # Also accept the Hermes session-token header (token mode).
        token = websocket.headers.get("x-hermes-session-token", "")
        if cfg.session_token and token and _digest_equal(
            token, cfg.session_token
        ):
            # Cut-aware: a token revoked by revoke-all (or this device
            # by token logout) cannot reconnect with the header.
            principal = await _token_principal(
                cfg,
                user_agent=websocket.headers.get("user-agent", ""),
                client_host=(
                    websocket.client.host if websocket.client else "unknown"
                ),
            )
    if principal is None:
        await websocket.close(code=4401)
        return
    await websocket.accept()
    conn = _Connection(websocket, principal)
    _live_connections.add(conn)
    try:
        await conn.event("gateway.ready", "", {
            "session_authority": False,
            "change_events": False,
            "server": "leo-dashboard-compat",
        })
        while True:
            raw = await websocket.receive_text()
            if len(raw) > MAX_WS_FRAME_CHARS:
                await conn.send({
                    "jsonrpc": "2.0", "id": None,
                    "error": {"code": -32600, "message": "frame too large"},
                })
                continue
            try:
                frame = json.loads(raw)
            except (TypeError, ValueError):
                await conn.send({
                    "jsonrpc": "2.0", "id": None,
                    "error": {"code": -32700, "message": "parse error"},
                })
                continue
            if not isinstance(frame, dict):
                continue
            method = frame.get("method")
            frame_id = frame.get("id")
            # Revalidate on every frame (RPCs and server-request answers
            # alike): revoke-all/logout close the socket from the registry,
            # and this catches disable, credential rotation and session
            # expiry on an established socket. A cheap kv read per frame.
            if conn.closed or not await _principal_still_valid(principal):
                if frame_id is not None:
                    await conn.send({
                        "jsonrpc": "2.0", "id": frame_id,
                        "error": {"code": -32001,
                                  "message": "session revoked or expired"},
                    })
                conn.close()
                with contextlib.suppress(Exception):
                    await websocket.close(code=4401)
                return
            if not isinstance(method, str):
                # A response frame answering one of our server requests.
                if isinstance(frame_id, str):
                    conn.settle_server_request(frame_id, frame)
                continue
            params = frame.get("params")
            if not isinstance(params, dict):
                params = {}
            try:
                result = await _dispatch_rpc(conn, method, params)
            except _RpcError as exc:
                if frame_id is not None:
                    await conn.send({
                        "jsonrpc": "2.0", "id": frame_id,
                        "error": {"code": exc.code, "message": exc.message},
                    })
                continue
            except Exception as exc:  # noqa: BLE001 - one bad RPC, socket lives
                _LOG.exception("dashboard compat RPC %s failed", method)
                if frame_id is not None:
                    await conn.send({
                        "jsonrpc": "2.0", "id": frame_id,
                        "error": {
                            "code": -32603,
                            "message": f"internal error ({type(exc).__name__})",
                        },
                    })
                continue
            if frame_id is not None:
                await conn.send({
                    "jsonrpc": "2.0", "id": frame_id, "result": result,
                })
    except WebSocketDisconnect:
        pass
    finally:
        _live_connections.discard(conn)
        conn.close()


__all__ = [
    "DASHBOARD_COMPAT_EXACT_PATHS",
    "DASHBOARD_COMPAT_PATH_PREFIXES",
    "COOKIE_NAME",
    "CompatConfig",
    "is_dashboard_compat_path",
    "resolve_config",
    "router",
    "set_app_provider",
]
