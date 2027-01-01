"""Real diagnostics for ``leo doctor``.

Each check returns one pass/fail row with a redacted detail line. Only safe,
reversible repairs are attempted under ``--fix``: recreating missing local
directories/database and restarting a stopped service. Bad credentials, wrong
model ids and missing secrets are reported, never guessed at or rewritten.
"""

from __future__ import annotations

import asyncio
import os
import sqlite3
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable
from urllib.parse import quote

import yaml
from pydantic import ValidationError

from . import service_control
from .config import Settings
from .models.catalog import probe_provider
from .onboarding_wizard import default_env_file, load_env_file

# Credentials each channel adapter needs, by the adapter's own channel name.
# ``whatsapp`` is the Meta Cloud API adapter; ``whatsapp_web`` is the local
# device-link bridge, which carries no credentials of its own (the linked
# session is the transport). A channel not listed here needs no env credential.
_CHANNEL_CREDENTIALS = {
    "telegram": ("TELEGRAM_BOT_TOKEN",),
    "whatsapp": ("WHATSAPP_CLOUD_TOKEN", "WHATSAPP_PHONE_NUMBER_ID"),
    "whatsapp_web": (),
}


def _service_status() -> dict[str, Any]:
    """The installed service's state, from the scope-aware service control.

    ``service_control`` asks the system manager first and ``--user`` second, so
    a system-level unit (the shipped template) is found exactly like a user
    unit. ``ok`` is False only when the unit is known and not running; an
    unknown unit is reported as such rather than as a stopped service.
    """
    snapshot = service_control.status()
    scope = snapshot.as_dict().get("scope")
    where = f" ({scope} scope)" if scope else ""
    no_service = (
        snapshot.manager == "none"
        or (snapshot.manager == "systemd" and scope is None)
        or (snapshot.manager == "launchd" and snapshot.detail == "not loaded")
    )
    if snapshot.running:
        detail = f"{snapshot.name} running{where}, pid {snapshot.pid}"
    elif no_service:
        detail = (
            f"no unit named {snapshot.name or service_control.DEFAULT_SYSTEMD_UNIT} "
            "found in the system or user manager"
            if snapshot.manager == "systemd"
            else f"{snapshot.name or snapshot.manager}: {snapshot.detail or 'not loaded'}"
        )
    else:
        detail = f"{snapshot.name} not running{where} ({snapshot.detail or 'unknown'})"
    restarts = snapshot.extra.get("restarts")
    if not no_service and isinstance(restarts, str) and restarts.strip():
        restarts = restarts.strip()
        restart_label = "automatic restart" if restarts == "1" else "automatic restarts"
        detail += f"; {restarts} {restart_label}"
    else:
        restarts = None
    return {
        "ok": snapshot.running or no_service,
        "active": snapshot.running,
        "manager": snapshot.manager,
        "scope": scope,
        "detail": detail,
        "restarts": restarts,
    }


def _restart_service() -> dict[str, Any]:
    """Safe repair for a stopped service: restart the detected unit."""
    report = service_control.restart()
    return {
        "ok": bool(report.get("restarted")),
        "detail": (
            "service restarted"
            if report.get("restarted")
            else f"restart failed: {report.get('error') or 'unknown error'}"
        ),
    }


_DEPENDENT_CHECKS = (
    "keys",
    "provider",
    "models",
    "database",
    "service",
    "channels",
    "voice",
)


def resolve_config_path(config_path: str | Path | None = None) -> Path:
    return Path(config_path or os.getenv("LEO_CONFIG", "leo.yaml")).expanduser().resolve()


def format_config_error(exc: BaseException, path: Path) -> str:
    """Summarize a config load failure without echoing raw YAML or secret values."""
    prefix = f"invalid config at {path}: {type(exc).__name__}"
    if isinstance(exc, ValidationError):
        codes = sorted({str(err.get("type") or "validation_error") for err in exc.errors()})
        summary = ", ".join(codes[:3])
        if len(codes) > 3:
            summary += f", +{len(codes) - 3} more"
        count = exc.error_count()
        noun = "error" if count == 1 else "errors"
        return f"{prefix} ({count} validation {noun}: {summary})" if summary else prefix
    cause = exc.__cause__
    if isinstance(cause, yaml.YAMLError):
        mark = getattr(cause, "problem_mark", None)
        if mark is not None:
            return f"{prefix} (invalid YAML at line {mark.line + 1}, column {mark.column + 1})"
        return f"{prefix} (invalid YAML)"
    text = str(exc)
    if text.startswith("Config root must be a mapping:"):
        return f"{prefix} (config root must be a mapping)"
    token = text.split(" ", 1)[0]
    if token.startswith("LEO_") and token.replace("_", "").isalnum():
        return f"{prefix} (invalid environment override {token})"
    return prefix


@dataclass
class CheckResult:
    name: str
    ok: bool
    detail: str
    fixable: bool = False
    fixed: bool = False
    skipped: bool = False

    def as_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "check": self.name,
            "ok": self.ok,
            "detail": self.detail,
            "fixable": self.fixable,
            "fixed": self.fixed,
        }
        if self.skipped:
            payload["skipped"] = True
        return payload


@dataclass
class _Check:
    name: str
    run: Callable[[], tuple[bool, str]]
    repair: Callable[[], tuple[bool, str]] | None = None


def _config_check(settings_source: Callable[[], Settings], path: Path) -> _Check:
    def run() -> tuple[bool, str]:
        if not path.exists():
            return False, f"config file not found: {path}"
        try:
            settings_source()
        except (ValueError, OSError) as exc:
            return False, format_config_error(exc, path)
        return True, f"config parsed: {path}"

    return _Check("config", run)


def _keys_check(settings: Settings, env_file: Path) -> _Check:
    def run() -> tuple[bool, str]:
        needed = sorted({
            provider.api_key_env
            for provider in settings.models.providers.values()
            if provider.enabled and provider.api_key_env
        })
        if not needed:
            return True, "no key-backed providers configured (names only)"
        # The process environment is authoritative: a shell export, a CI
        # variable or a key the wizard just loaded all satisfy the check. Only
        # when a name is genuinely absent do we report the env-file gap, so a
        # missing default file cannot fail a healthy setup.
        missing = [name for name in needed if not (os.getenv(name) or "").strip()]
        if not missing:
            return True, f"key names set: {', '.join(needed)}"
        if not env_file.is_file():
            return False, (
                f"missing env file {env_file}; missing key names: {', '.join(missing)}"
            )
        return False, f"missing key env var(s): {', '.join(missing)}"

    return _Check("keys", run)


def _catalog_unavailable(detail: str) -> bool:
    """True when a probe failure is the catalog *metadata*, not inference.

    A 404 on ``/models`` says the provider has no model-list endpoint (or the
    base URL points past it); chat completions can still work on the same
    endpoint. Authentication, unreachable and rate-limit failures are about
    the connection itself, so they remain real failures.
    """
    text = str(detail or "").lower()
    return "catalog endpoint unavailable" in text or "catalog returned no json" in text


def _provider_check(settings: Settings, probe: Callable[..., Any]) -> _Check:
    """Inference readiness of the default provider, separate from its catalog.

    The probe only reads the model catalog, so its verdict is one of three
    things -- not two:

    * inference reachable (the key is accepted): PASS;
    * inference reachable but the catalog endpoint 404s: PASS, with the
      catalog reported unavailable. The model list is metadata; a working
      default model must not be blamed for it, and switching the default on
      that basis would be wrong;
    * authentication rejected / unreachable / rate limited: FAIL, because
      that is the connection inference itself would use.
    """

    def run() -> tuple[bool, str]:
        name = settings.models.default
        provider = settings.models.providers.get(name)
        if provider is None:
            return False, f"default provider {name!r} is not configured"
        if not provider.enabled:
            return False, f"default provider {name!r} is disabled"
        if provider.kind == "chatgpt-device":
            from leo.codex_device import catalog

            if provider.model not in catalog(settings.paths.data):
                return False, "Connect Codex with /chatgpt login"
            return True, f"{name} in cached Codex catalog. Check sign-in with /chatgpt status."
        if provider.kind == "chatgpt":
            from leo.chatgpt import PlanError, manage

            try:
                available = manage(settings.paths.data, "refresh")
            except PlanError as exc:
                return False, str(exc)
            return name in available, f"{name} is {'available' if name in available else 'unavailable'} on this ChatGPT plan"
        if provider.kind == "mock" or not provider.base_url:
            return True, f"{name}: offline provider, no live probe required"
        key = os.getenv(provider.api_key_env) if provider.api_key_env else None
        extra_headers: dict[str, str] = {
            str(h): str(v) for h, v in (provider.extra_headers or {}).items()
        }
        missing_header_envs: list[str] = []
        for header, env_name in (provider.extra_header_env or {}).items():
            var = str(env_name)
            val = os.getenv(var)
            if not val:
                missing_header_envs.append(var)
            else:
                extra_headers[str(header)] = val
        if missing_header_envs:
            return False, (
                f"{name}: missing required header env var(s): "
                f"{', '.join(missing_header_envs)}"
            )
        probe_kwargs: dict[str, Any] = {
            "api_key": key,
            "kind": provider.kind,
            "timeout": float(provider.timeout_seconds or 8.0),
        }
        if extra_headers:
            probe_kwargs["extra_headers"] = extra_headers
        verdict = probe(provider.base_url, **probe_kwargs)
        if _catalog_unavailable(verdict.detail):
            # The model-list endpoint is metadata, not inference. Report it as
            # unavailable and keep the default model: recommending a switch on
            # a 404 would move a working setup onto a worse fallback.
            return True, (
                f"{name}: inference configured; catalog metadata unavailable "
                f"({verdict.detail}) -- not a model failure"
            )
        if not verdict.ok:
            return False, f"{name}: {verdict.detail}"
        return True, f"{name}: key accepted ({verdict.detail})"

    return _Check("provider", run)


def _models_check(settings: Settings, path: Path) -> _Check:
    def run() -> tuple[bool, str]:
        providers = settings.models.providers
        # Settings.load repairs dead default/fallback names at runtime, which
        # would hide the very misconfiguration a doctor run must report.
        raw: dict[str, Any] = {}
        if path.is_file():
            try:
                loaded = yaml.safe_load(path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    raw = loaded
            except (OSError, yaml.YAMLError):
                pass
        declared = raw.get("models") if isinstance(raw.get("models"), dict) else {}
        default = declared.get("default", settings.models.default)
        fallback = declared.get("fallback", settings.models.fallback)
        problems: list[str] = []
        roles = [("default", default), ("fallback", fallback)]
        vision_cfg = settings.models.vision
        vision_active = (
            vision_cfg.enabled and vision_cfg.mode != "off" and bool(vision_cfg.provider)
        )
        if vision_active:
            # An enabled vision slot must resolve like default/fallback;
            # otherwise doctor calls a broken image setup healthy.
            roles.append(("vision", vision_cfg.provider))
        for role, name in roles:
            if not name:
                continue
            provider = providers.get(name)
            if provider is None:
                problems.append(f"{role}={name} (not configured)")
            elif not provider.enabled:
                problems.append(f"{role}={name} (disabled)")
            elif not provider.model.strip():
                problems.append(f"{role}={name} (no model id)")
        if problems:
            return False, "unresolvable model slot(s): " + ", ".join(problems)
        parts = [f"default={default}"]
        if fallback:
            parts.append(f"fallback={fallback}")
        if vision_active:
            parts.append(f"vision={vision_cfg.provider}")
        return True, ", ".join(parts)

    return _Check("models", run)


def _db_check(settings: Settings) -> _Check:
    def run() -> tuple[bool, str]:
        path = settings.db_path
        if not path.is_file():
            return False, f"database not found: {path}"
        try:
            uri = f"file:{quote(str(path.resolve()))}?mode=ro"
            with sqlite3.connect(uri, uri=True, timeout=5.0) as conn:
                conn.execute("SELECT 1").fetchone()
                result = conn.execute("PRAGMA quick_check").fetchone()
            if result and str(result[0]).lower() != "ok":
                return False, f"database integrity check failed: {result[0]}"
        except sqlite3.Error as exc:
            return False, f"database unreadable: {type(exc).__name__}"
        return True, f"database readable: {path}"

    def repair() -> tuple[bool, str]:
        from . import db

        try:
            settings.ensure_dirs()
            asyncio.run(db.initialize(settings.db_path))
        except (OSError, sqlite3.Error) as exc:
            return False, f"database repair failed: {type(exc).__name__}"
        return True, f"recreated database directories and schema: {settings.db_path}"

    return _Check("database", run, repair)


def _service_check(
    status: Callable[..., dict[str, Any]],
    repair_service: Callable[..., dict[str, Any]] | None = None,
) -> _Check:
    def run() -> tuple[bool, str]:
        current = status()
        return bool(current.get("ok")), str(current.get("detail", "unknown service state"))

    def repair() -> tuple[bool, str]:
        restarted = (repair_service or _restart_service)()
        return bool(restarted.get("ok")), str(restarted.get("detail", "restart failed"))

    return _Check("service", run, repair)


def _whatsapp_bridge_ready() -> bool:
    """Whether the local device-link bridge is in use (ready and linked).

    The bridge is a separate opt-in process, so its readiness is read offline
    from the pinned files it needs (Node plus its dependencies) and from a
    linked session -- never by launching it. A bridge that is linked and ready
    is the transport for ``whatsapp_web``; the Cloud API adapter
    (``whatsapp``) is the only WhatsApp sender that needs WHATSAPP_CLOUD_TOKEN.
    """
    try:
        from .integrations.whatsapp_link import bridge_status

        report = bridge_status()
    except Exception:  # noqa: BLE001 - an unreadable bridge is "not in use"
        return False
    return bool(report.get("ready")) and bool(report.get("linked"))


def _channels_check(
    settings: Settings, bridge: Callable[[], bool] | None = None,
) -> _Check:
    """Credential readiness per active channel, for the adapter actually used.

    A WhatsApp policy can be served by two different adapters: the Meta Cloud
    API one (needs WHATSAPP_CLOUD_TOKEN + WHATSAPP_PHONE_NUMBER_ID) or the local
    device-link bridge (``whatsapp_web``, which carries no credentials -- the
    linked session is the transport). Checking the Cloud token against a bridge
    deployment fails a working setup, so the bridge in use is resolved first.

    When neither can be determined the row reports *unknown* (ok, with a WARN
    detail) rather than failing: doctor must not assert a missing credential it
    could not attribute to the running adapter.
    """
    bridge_probe = bridge or _whatsapp_bridge_ready

    def run() -> tuple[bool, str]:
        policies = settings.channels.policies
        active = {
            name: policy for name, policy in policies.items()
            if policy.mode != "deny"
        }
        if not active:
            return True, "no external channels configured"
        problems: list[str] = []
        unknown: list[str] = []
        ok: list[str] = []
        bridge_ready = bridge_probe() if "whatsapp" in active else False
        for name, policy in sorted(active.items()):
            if name == "whatsapp":
                if bridge_ready:
                    ok.append("whatsapp (web bridge)")
                    continue
                if not (os.getenv("WHATSAPP_CLOUD_TOKEN") or "").strip() and not (
                    os.getenv("WHATSAPP_PHONE_NUMBER_ID") or ""
                ).strip():
                    unknown.append(
                        "whatsapp: no Cloud API token and the local bridge is not "
                        "linked/ready; cannot tell which adapter will serve"
                    )
                    continue
            for env_name in _CHANNEL_CREDENTIALS.get(name, ()):
                if not (os.getenv(env_name) or "").strip():
                    problems.append(f"{name}: missing {env_name}")
                    break
            else:
                if policy.mode == "allowlist" and not policy.allow:
                    problems.append(f"{name}: empty allowlist")
                else:
                    ok.append(name)
        if problems:
            return False, "; ".join(problems)
        if unknown:
            return True, "WARN " + "; ".join(unknown)
        return True, f"channels verified (names only): {', '.join(ok)}"

    return _Check("channels", run)


def _stt_check(settings: Settings) -> _Check:
    """Voice-note transcription readiness, offline (no tokens spent).

    A closed switch is a deliberate configuration, not a defect, so it reports
    ok with the exact variable to set. An enabled-but-unusable setup is a
    failure naming the missing half, because that is the case that silently
    turns every voice note into "please send text".

    ``settings`` is passed through so this row describes the same config as the
    other checks — ``leo doctor --config X`` used to report voice readiness
    against ``LEO_CONFIG``/``./leo.yaml`` instead.
    """

    def run() -> tuple[bool, str]:
        try:
            from .integrations.transcription import stt_status
        except Exception as exc:  # noqa: BLE001 - report, never crash doctor
            return False, f"transcription module unavailable: {type(exc).__name__}"
        status = stt_status(settings)
        detail = (
            f"enabled={status['enabled']} provider={status['provider'] or '-'} "
            f"kind={status['kind'] or '-'} model={status['model']} "
            f"audio_block={status['audio_block']}"
        )
        if status["ready"]:
            # "Ready" means the switch is on, the surface is OpenAI-compatible
            # and a key exists. It does NOT prove the model accepts audio: the
            # gateway forwards audio only to specific models, so a fresh install
            # could PASS here and fail every voice note. Say what is proven.
            return True, "configuration looks complete; audio route not verified; " + detail
        if not status["enabled"]:
            return True, "voice transcription disabled (deliberate); " + detail
        return False, status["reason"] + "; " + detail

    return _Check(name="voice", run=run)


def run_diagnostics(
    settings: Settings | None,
    *,
    config_path: str | Path | None = None,
    env_file: str | Path | None = None,
    fix: bool = False,
    probe: Callable[..., Any] | None = None,
    service: Callable[..., dict[str, Any]] | None = None,
    service_repair: Callable[..., dict[str, Any]] | None = None,
    config_source: Callable[[], Settings] | None = None,
    bridge: Callable[[], bool] | None = None,
) -> list[CheckResult]:
    """Run every check once; with ``fix``, retry only safely repaired rows."""
    path = resolve_config_path(config_path)
    env = Path(env_file) if env_file else default_env_file()
    env = env.expanduser().resolve()
    # The launcher sources this file; direct `python -m leo... doctor` must see
    # the same credentials for the check to be truthful.
    for name, value in load_env_file(env).items():
        os.environ.setdefault(name, value)

    config_check = _config_check(config_source or (lambda: Settings.load(path)), path)
    if settings is None:
        ok, detail = config_check.run()
        return [
            CheckResult(config_check.name, ok, detail),
            *(
                CheckResult(
                    name,
                    False,
                    "skipped (config could not be loaded)",
                    skipped=True,
                )
                for name in _DEPENDENT_CHECKS
             ),
        ]

    checker = probe or probe_provider
    status = service or _service_status
    checks = [
        config_check,
        _keys_check(settings, env),
        _provider_check(settings, checker),
        _models_check(settings, path),
        _db_check(settings),
        _service_check(status, service_repair),
        _channels_check(settings, bridge),
        _stt_check(settings),
    ]
    results: list[CheckResult] = []
    for check in checks:
        ok, detail = check.run()
        fixed = False
        if not ok and fix and check.repair is not None:
            repaired, repair_detail = check.repair()
            if repaired:
                ok, detail = check.run()
                fixed = ok
            if not ok:
                detail = f"{detail} ({repair_detail})" if repair_detail else detail
        results.append(
            CheckResult(check.name, ok, detail, fixable=check.repair is not None, fixed=fixed)
        )
    return results
