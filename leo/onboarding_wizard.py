"""Shared building blocks for ``leo onboard``.

The wizard writes non-secret configuration to YAML and credentials only to a
private environment file. Every step is reachable from the CLI; the flow itself
is a library function so tests can drive it without a terminal, a network or a
real service manager.
"""

from __future__ import annotations

import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

import yaml

from .config import Settings
from .models.catalog import RATE_LIMIT_DETAIL, ProbeResult, probe_provider
from .models.presets import PRESETS, build_provider_entry

_ENV_NAME = re.compile(r"^[A-Z][A-Z0-9_]{1,63}$")
_CHANNELS = ("telegram", "whatsapp")
_CHOICES = ("none", "telegram", "whatsapp", "both")


def _tier_env(base: str | None, tier: str) -> str | None:
    """Derive a per-tier env NAME from the provider's primary key name.

    ``OPENROUTER_API_KEY`` + ``fallback_1`` becomes
    ``OPENROUTER_FALLBACK_1_API_KEY`` so one tier can be rotated alone.
    """
    if not base:
        return None
    suffix = f"_{tier.upper()}"
    for tail in ("_API_KEY", "_KEY"):
        if base.endswith(tail):
            return f"{base[:-len(tail)]}{suffix}{tail}"
    return f"{base}{suffix}_KEY"


def default_env_file() -> Path:
    """Private env file shared by the launcher, services and the wizard."""
    return Path(os.getenv("LEO_ENV_FILE", str(Path.home() / ".config" / "leo" / "env"))).expanduser()


def load_env_file(path: str | Path | None = None) -> dict[str, str]:
    """Parse ``KEY=value`` / ``export KEY=value`` lines without executing them."""
    target = Path(path) if path else default_env_file()
    values: dict[str, str] = {}
    if not target.is_file():
        return values
    for line in target.read_text(encoding="utf-8").splitlines():
        entry = line.strip()
        if entry.startswith("export "):
            entry = entry[len("export "):].lstrip()
        if not entry or entry.startswith("#") or "=" not in entry:
            continue
        name, value = entry.split("=", 1)
        name = name.strip()
        if not _ENV_NAME.match(name):
            continue
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
            value = value[1:-1]
        values[name] = value
    return values


def apply_env_file(path: str | Path | None = None) -> dict[str, str]:
    """Load an env file into this process; never override an explicit export."""
    values = load_env_file(path)
    for name, value in values.items():
        os.environ.setdefault(name, value)
    return values


def write_env_file(path: str | Path, updates: dict[str, str]) -> Path:
    """Merge credential values into a 0600 env file (values never go to YAML)."""
    target = Path(path).expanduser()
    for name, value in updates.items():
        if not _ENV_NAME.match(name):
            raise ValueError(f"invalid environment variable name: {name!r}")
        if not isinstance(value, str):
            raise ValueError(f"value for {name} must be text")
    target.parent.mkdir(parents=True, exist_ok=True)
    lines: list[str] = []
    if target.is_file():
        lines = target.read_text(encoding="utf-8").splitlines()
    replaced: set[str] = set()
    rendered: list[str] = []
    for line in lines:
        entry = line.strip()
        candidate = entry[len("export "):].lstrip() if entry.startswith("export ") else entry
        name = candidate.split("=", 1)[0].strip() if "=" in candidate else ""
        if name in updates:
            if name not in replaced:
                rendered.append(f"{name}={shlex.quote(updates[name])}")
                replaced.add(name)
            # Later duplicates of an updated name are dropped: readers take
            # the last line, so keeping one would shadow the new value.
        else:
            rendered.append(line)
    for name, value in updates.items():
        if name not in replaced:
            rendered.append(f"{name}={shlex.quote(value)}")
    content = "\n".join(rendered).rstrip("\n") + "\n"
    fd, tmp = tempfile.mkstemp(dir=str(target.parent), prefix=f".{target.name}.")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            os.chmod(tmp, 0o600)
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, target)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise
    os.chmod(target, 0o600)
    return target


@dataclass
class WizardAnswers:
    """Answers gathered interactively or from non-interactive CLI options."""

    mode: str = "quick"
    preset: str = "openrouter"
    api_key: str | None = None
    api_key_env: str | None = None
    base_url: str | None = None
    model: str | None = None
    fallback_models: list[str] = field(default_factory=list)
    # R6 per-tier credentials: each slot can have its own env NAME and value.
    # Missing/blank entries fall back to the provider's primary key.
    fallback_key_envs: list[str | None] = field(default_factory=list)
    fallback_keys: list[str | None] = field(default_factory=list)
    vision_model: str | None = None
    vision_key_env: str | None = None
    vision_key: str | None = None
    channels: list[str] = field(default_factory=list)
    channel_owners: dict[str, list[str]] = field(default_factory=dict)
    telegram_token: str | None = None
    whatsapp_token: str | None = None
    whatsapp_phone_id: str | None = None
    install_service: bool = True
    skip_probe: bool = False


@dataclass
class WizardResult:
    ok: bool
    steps: list[dict[str, str]] = field(default_factory=list)
    error: str | None = None
    config_path: str = ""
    env_file: str = ""
    models: tuple[str, ...] = ()

    def as_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "steps": self.steps,
            "error": self.error,
            "config_path": self.config_path,
            "env_file": self.env_file,
            "models": list(self.models),
        }


def _step(name: str, detail: str) -> dict[str, str]:
    return {"step": name, "detail": detail}


def _preserve_transport(existing: Any, entry: dict[str, Any]) -> dict[str, Any]:
    """Keep fields a preset does not model: gateway headers, context, costs, timeouts.

    Re-running setup rebuilds each slot from the preset; without this merge a
    fallback or vision slot would silently lose the operator's transport
    details. Fields the new entry already decided (model, key env) win.
    The wizard creates these slots as active providers, so a stale
    ``enabled: false`` from a broken setup is not carried over.
    Mapping fields (extra_headers, extra_header_env) merge key by key, so
    operator-added keys a preset does not define survive a re-run while the
    preset's own keys still win on a conflict. Header names are
    case-insensitive, so an existing spelling of a preset-owned header
    (``user-agent`` for ``User-Agent``) is dropped rather than kept
    alongside the preset key.
    """
    if isinstance(existing, dict):
        for field_name, field_value in existing.items():
            # A slot the wizard (re)creates as default, fallback or vision must be
            # enabled; a stale `enabled: false` from a broken setup would otherwise
            # survive the re-run and disable the provider the user just configured.
            if field_name == "enabled":
                continue
            current = entry.get(field_name)
            if isinstance(field_value, dict) and isinstance(current, dict):
                if field_name in ("extra_headers", "extra_header_env"):
                    preset_names = {str(key).lower() for key in current}
                    field_value = {
                        key: value
                        for key, value in field_value.items()
                        if str(key).lower() not in preset_names
                    }
                entry[field_name] = {**field_value, **current}
            else:
                entry.setdefault(field_name, field_value)
    entry["enabled"] = True
    return entry


# Friendly names users type for a preset whose canonical provider name differs.
_PRESET_ALIASES = {"opencode": "opencode-go", "go": "opencode-go"}


def _resolve_preset(preset: str) -> tuple[str, dict[str, Any]]:
    name = (preset or "").strip().lower()
    name = _PRESET_ALIASES.get(name, name)
    if name not in PRESETS:
        raise ValueError(f"unknown preset {preset!r}; choose one of: {', '.join(sorted(PRESETS))}")
    return name, PRESETS[name]


def _channel_list(channels: list[str]) -> list[str]:
    selected: list[str] = []
    for item in channels:
        name = (item or "").strip().lower()
        if name in ("both", "all"):
            selected.extend(_CHANNELS)
        elif name == "none" or not name:
            continue
        elif name in _CHANNELS:
            selected.append(name)
        else:
            raise ValueError(f"unknown channel {item!r}; choose from: {', '.join(_CHOICES)}")
    return list(dict.fromkeys(selected))


def _owners(values: list[str]) -> list[str]:
    return [item.strip() for item in values if str(item).strip()]


def _config_data(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    loaded = yaml.safe_load(path.read_text(encoding="utf-8"))
    return loaded if isinstance(loaded, dict) else {}


def _write_config(
    path: Path, data: dict[str, Any], *, backup_suffix: str = ".bak-onboard"
) -> Path:
    """Validate first, then replace the config atomically with a backup."""
    Settings.model_validate(data)
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.is_file():
        backup = path.with_name(f"{path.name}{backup_suffix}")
        shutil.copy2(path, backup)
    rendered = yaml.safe_dump(data, sort_keys=False, allow_unicode=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=f".{path.name}.")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(rendered)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise
    return path


def run_wizard(
    answers: WizardAnswers,
    *,
    config_path: str | Path,
    env_file: str | Path | None = None,
    repo_dir: str | Path | None = None,
    probe: Callable[..., ProbeResult] | None = None,
    catalog: Callable[..., Any] | None = None,
    service_installer: Callable[..., dict[str, Any]] | None = None,
) -> WizardResult:
    """Validate the key first, then update config, env file and service.

    Re-running updates the same slot names, so it never duplicates providers or
    drops unrelated configuration.
    """
    result = WizardResult(ok=False, config_path=str(config_path), env_file="")
    try:
        mode = (answers.mode or "quick").strip().lower()
        if mode not in ("quick", "advanced"):
            raise ValueError("mode must be quick or advanced")
        name, template = _resolve_preset(answers.preset)
        result.steps.append(_step("mode", mode))
        result.steps.append(_step("provider", f"{name} ({template['kind']})"))

        env_target = Path(env_file) if env_file else default_env_file()
        result.env_file = str(env_target)
        env_name = answers.api_key_env or template.get("api_key_env")
        if env_name and not _ENV_NAME.match(env_name):
            raise ValueError(
                f"invalid api_key_env {env_name!r}: must be an environment-variable NAME "
                "matching ^[A-Z][A-Z0-9_]{1,63}$ (e.g. CUSTOM_KEY)"
            )
        if answers.api_key is not None and not str(answers.api_key).strip():
            raise ValueError("API key must not be empty")
        if (
            answers.api_key is None and env_name
            and not (os.getenv(env_name) or load_env_file(env_target).get(env_name))
        ):
            raise ValueError(f"missing credential: set {env_name} or paste a key")

        # A preset can require non-secret gateway headers backed by env vars
        # (opencode-go's session id). Without a value the provider fails closed,
        # so mint a stable one on first run and keep it in the private env file.
        header_env: dict[str, str] = {}
        for var_name in (template.get("extra_header_env") or {}).values():
            var_name = str(var_name)
            if not _ENV_NAME.match(var_name):
                raise ValueError(f"invalid extra header environment name: {var_name!r}")
            header_env[var_name] = (
                os.getenv(var_name)
                or load_env_file(env_target).get(var_name)
                or os.urandom(16).hex()
            )
        extra_headers = dict(template.get("extra_headers") or {})
        for header, var_name in (template.get("extra_header_env") or {}).items():
            extra_headers[str(header)] = header_env[str(var_name)]

        # Validate before any file is touched. The probe is a single cheap GET
        # (catalog read) and no response body or key is retained in the result.
        check = probe or probe_provider
        key = answers.api_key if answers.api_key is not None else (
            os.getenv(env_name) if env_name else None
        )
        if key is None and env_name:
            key = load_env_file(env_target).get(env_name)
        verdict = check(
            answers.base_url or template.get("base_url") or "",
            api_key=key,
            kind=template["kind"],
            skip=answers.skip_probe,
            extra_headers=extra_headers or None,
        )
        if not verdict.ok:
            raise ValueError(f"key validation failed: {verdict.detail}")
        result.steps.append(_step("key", f"validated via {env_name or 'local provider'}; value hidden"))

        # Model choice uses the live catalog when available; a second call is
        # avoided when the probe already returned the list.
        models = tuple(verdict.models or ())
        if catalog and not models:
            listed = catalog(
                answers.base_url or template.get("base_url") or "",
                api_key=key, kind=template["kind"],
                extra_headers=extra_headers or None,
            )
            models = tuple(getattr(listed, "models", listed) or ())
            if not models and not answers.model and getattr(listed, "detail", "") == RATE_LIMIT_DETAIL:
                raise ValueError(RATE_LIMIT_DETAIL)
        if not models and not answers.model:
            raise ValueError(
                "no model id available: pass --model or choose a provider with a live catalog"
            )
        model = (answers.model or (models[0] if models else "")).strip()
        if not model:
            raise ValueError("model id must not be empty")
        result.models = models

        # Read the existing routing before mutating it: a re-run that names no
        # fallback must keep the operator's working fallback, not wipe it.
        config = Path(config_path).expanduser().resolve()
        data = _config_data(config)
        existing_models = data.get("models") if isinstance(data.get("models"), dict) else {}
        existing_fallback = existing_models.get("fallback")

        fallbacks = [item.strip() for item in answers.fallback_models if str(item).strip()]
        if mode == "quick" and not fallbacks and not existing_fallback and len(models) > 1:
            fallbacks = [models[1]]
        routed = fallbacks[0] if fallbacks else (existing_fallback or "none")
        detail = f"default={model}; fallback={routed}"
        if len(fallbacks) > 1:
            detail += f"; {len(fallbacks) - 1} extra slot(s) configured but not routed"
        result.steps.append(_step("model", detail))
        vision_model = (answers.vision_model or "").strip()
        if mode == "quick" and not vision_model and "vision" in template["capabilities"]:
            # QuickStart uses the selected model's declared vision capability;
            # Advanced lets the operator name a different vision slot.
            vision_model = model
        if vision_model:
            result.steps.append(_step("vision", f"model={vision_model}"))

        channels = _channel_list(answers.channels)
        result.steps.append(_step("channel", ", ".join(channels) if channels else "none"))

        updates: dict[str, str] = {}
        if header_env:
            updates.update(header_env)
            result.steps.append(_step("gateway headers", ", ".join(sorted(header_env))))
        # Persist the key even when it came from an exported shell variable or
        # a previous env file: services and the launcher read the env file, not
        # the shell that happened to run the wizard.
        if env_name and key:
            updates[env_name] = key
        # R6: every tier gets its own env NAME so one slot can be rotated
        # without touching the others. An explicit name from the CLI wins;
        # otherwise it is derived from the provider's primary name. The value
        # falls back to the primary key, then to an export or the existing file.
        fallback_envs: list[str | None] = []
        for index in range(1, len(fallbacks) + 1):
            explicit_env = (
                answers.fallback_key_envs[index - 1]
                if index - 1 < len(answers.fallback_key_envs) else None
            )
            slot_env = (
                (str(explicit_env).strip() if explicit_env else None)
                or _tier_env(env_name, f"fallback_{index}")
            )
            if slot_env and not _ENV_NAME.match(slot_env):
                raise ValueError(f"invalid fallback api_key_env: {slot_env!r}")
            fallback_envs.append(slot_env)
            explicit_key = (
                answers.fallback_keys[index - 1]
                if index - 1 < len(answers.fallback_keys) else None
            )
            slot_key = str(explicit_key).strip() if explicit_key is not None else ""
            if slot_env and not slot_key:
                slot_key = (
                    os.getenv(slot_env)
                    or load_env_file(env_target).get(slot_env)
                    or key or ""
                )
            if slot_env and slot_key:
                updates[slot_env] = slot_key
            elif slot_env:
                raise ValueError(f"missing credential for {slot_env}: export it or pass a key")

        vision_env: str | None = None
        if vision_model:
            explicit_env = answers.vision_key_env
            vision_env = (
                (str(explicit_env).strip() if explicit_env else None)
                or _tier_env(env_name, "vision")
            )
            if vision_env and not _ENV_NAME.match(vision_env):
                raise ValueError(f"invalid vision api_key_env: {vision_env!r}")
            explicit_key = answers.vision_key
            vision_value = str(explicit_key).strip() if explicit_key is not None else ""
            if vision_env and not vision_value:
                vision_value = (
                    os.getenv(vision_env)
                    or load_env_file(env_target).get(vision_env)
                    or key or ""
                )
            if vision_env and vision_value:
                updates[vision_env] = vision_value
            elif vision_env:
                raise ValueError(f"missing credential for {vision_env}: export it or pass a key")

        tier_envs = [item for item in [*fallback_envs, vision_env] if item]
        if tier_envs:
            result.steps.append(_step("tier keys", ", ".join(tier_envs)))

        telegram_owners = _owners(answers.channel_owners.get("telegram") or [])
        whatsapp_owners = _owners(answers.channel_owners.get("whatsapp") or [])
        if "telegram" in channels:
            if not answers.telegram_token:
                raise ValueError("telegram requires a bot token")
            updates["TELEGRAM_BOT_TOKEN"] = answers.telegram_token
            if telegram_owners:
                updates["TELEGRAM_ALLOWED_USER_IDS"] = ",".join(telegram_owners)
        if "whatsapp" in channels:
            if not answers.whatsapp_token or not answers.whatsapp_phone_id:
                raise ValueError("whatsapp requires a cloud token and phone number id")
            updates["WHATSAPP_CLOUD_TOKEN"] = answers.whatsapp_token
            updates["WHATSAPP_PHONE_NUMBER_ID"] = answers.whatsapp_phone_id

        models_cfg = data.setdefault("models", {})
        if not isinstance(models_cfg, dict):
            raise ValueError("models config must be a mapping")
        providers = models_cfg.setdefault("providers", {})
        if not isinstance(providers, dict):
            raise ValueError("models.providers must be a mapping")

        capabilities = list(template["capabilities"])
        entry = build_provider_entry(
            name, model, api_key_env=env_name,
            base_url=answers.base_url, capabilities=capabilities,
        )
        providers[name] = _preserve_transport(providers.get(name), entry)
        fallback_names: list[str] = []
        for index, fallback in enumerate(fallbacks, start=1):
            slot = f"{name}-fallback-{index}"
            providers[slot] = _preserve_transport(
                providers.get(slot),
                build_provider_entry(
                    name, fallback, api_key_env=fallback_envs[index - 1],
                    base_url=answers.base_url, capabilities=capabilities,
                ),
            )
            fallback_names.append(slot)
        if vision_model:
            vision_slot = f"{name}-vision"
            vision_caps = list(capabilities)
            if "vision" not in vision_caps:
                vision_caps.append("vision")
            providers[vision_slot] = _preserve_transport(
                providers.get(vision_slot),
                build_provider_entry(
                    name, vision_model, api_key_env=vision_env,
                    base_url=answers.base_url, capabilities=vision_caps,
                ),
            )
            vision_cfg = models_cfg.setdefault("vision", {})
            if not isinstance(vision_cfg, dict):
                raise ValueError("models.vision must be a mapping")
            vision_cfg["enabled"] = True
            vision_cfg["provider"] = vision_slot

        models_cfg["default"] = name
        # The router exposes one fallback slot; additional fallbacks stay as
        # configured slots for later use rather than silently changing routing.
        # With no fallback named on this run, keep the existing routing (B3).
        previous_default = str(existing_models.get("default") or "")
        if fallback_names:
            models_cfg["fallback"] = fallback_names[0]
        elif existing_fallback:
            models_cfg["fallback"] = existing_fallback
            # N7: an install created before per-tier keys kept the primary
            # env on the preserved slot. Give it the derived per-tier name
            # (and seed the value) so it can be rotated on its own. A preserved
            # name that IS the default entry is not a tier (N10).
            preserved = providers.get(existing_fallback)
            if (
                isinstance(preserved, dict)
                and env_name and key
                and existing_fallback not in (name, previous_default)
                and preserved.get("api_key_env") in (None, "", env_name)
            ):
                match = re.search(r"-fallback-(\d+)$", str(existing_fallback))
                tier = f"fallback_{match.group(1)}" if match else "fallback_1"
                slot_env = _tier_env(env_name, tier)
                if slot_env and _ENV_NAME.match(slot_env):
                    preserved["api_key_env"] = slot_env
                    updates[slot_env] = key
        else:
            models_cfg["fallback"] = None

        # N8: an Advanced re-run that names no vision model preserves the
        # existing vision slot verbatim, including a pre-fix shared env. Give
        # that slot the derived per-tier name and seed it, like the fallback.
        if not vision_model:
            existing_vision = (
                existing_models.get("vision")
                if isinstance(existing_models.get("vision"), dict) else {}
            )
            preserved_name = str(existing_vision.get("provider") or "")
            preserved = providers.get(preserved_name) if preserved_name else None
            if (
                isinstance(preserved, dict)
                and env_name and key
                and preserved_name not in (name, previous_default)
                and preserved.get("api_key_env") in (None, "", env_name)
            ):
                slot_env = _tier_env(env_name, "vision")
                if slot_env and _ENV_NAME.match(slot_env):
                    preserved["api_key_env"] = slot_env
                    updates[slot_env] = key

        channels_cfg = data.setdefault("channels", {})
        if not isinstance(channels_cfg, dict):
            raise ValueError("channels config must be a mapping")
        policies = channels_cfg.setdefault("policies", {})
        if not isinstance(policies, dict):
            raise ValueError("channels.policies must be a mapping")
        for channel, supplied in (("telegram", telegram_owners), ("whatsapp", whatsapp_owners)):
            if channel not in channels:
                continue
            # A re-run that names no owner keeps the existing allowlist. Hand-written
            # YAML may hold numeric ids, so entries are read as strings.
            existing = policies.get(channel)
            kept = existing.get("allow") if isinstance(existing, dict) else None
            owners = supplied or _owners(
                [str(item) for item in kept if item is not None]
                if isinstance(kept, list) else []
            )
            if not owners:
                raise ValueError(f"{channel} needs an allowlist; pass --{channel}-owner")
            policies[channel] = {"mode": "allowlist", "allow": owners}

        secrets = [value for value in (
            answers.api_key, answers.telegram_token, answers.whatsapp_token,
            answers.whatsapp_phone_id, answers.vision_key,
            *answers.fallback_keys, *header_env.values(),
        ) if value]
        Settings.model_validate(data)

        # Confirm the no-secrets invariant on the exact bytes we are about to
        # persist, before either file is written.
        rendered = yaml.safe_dump(data, sort_keys=False, allow_unicode=True)
        for secret in secrets:
            if secret in rendered:
                raise ValueError("refusing to write a credential value into the YAML config")

        _write_config(config, data)
        if updates:
            write_env_file(env_target, updates)
        result.steps.append(_step("config", f"updated {config}; keys only in {env_target}"))

        if answers.install_service:
            installer = service_installer or install_service
            service = installer(
                repo_dir=Path(repo_dir) if repo_dir else Path(__file__).resolve().parents[1],
                env_file=env_target, config_path=config,
            )
            if not service.get("ok"):
                raise ValueError(f"service install failed: {service.get('detail', 'unknown error')}")
            result.steps.append(_step("service", service.get("detail", "installed")))
        else:
            result.steps.append(_step("service", "skipped"))
        result.ok = True
        return result
    except (ValueError, OSError, yaml.YAMLError) as exc:
        result.error = str(exc)
        return result


@dataclass
class ConfigureResult:
    ok: bool
    steps: list[dict[str, str]] = field(default_factory=list)
    error: str | None = None
    config_path: str = ""
    env_file: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "steps": self.steps,
            "error": self.error,
            "config_path": self.config_path,
            "env_file": self.env_file,
        }


def _slot_copy(
    base: dict[str, Any], model: str, *, capabilities: list[str] | None = None
) -> dict[str, Any]:
    entry = dict(base)
    entry["model"] = model
    if capabilities is not None:
        entry["capabilities"] = list(capabilities)
    return entry


def configure(
    *,
    area: str,
    config_path: str | Path,
    env_file: str | Path | None = None,
    model: str | None = None,
    fallbacks: list[str] | tuple[str, ...] = (),
    clear_fallback: bool = False,
    vision_model: str | None = None,
    provider: str | None = None,
    key: str | None = None,
    key_env: str | None = None,
    add_channels: list[str] | tuple[str, ...] = (),
    remove_channels: list[str] | tuple[str, ...] = (),
    channel_owners: dict[str, list[str]] | None = None,
) -> ConfigureResult:
    """Change one area (models, key, channel) of an existing setup.

    Unlike :func:`run_wizard` this never probes a provider and never re-asks
    unrelated questions: it reads the current config, mutates one section,
    validates the whole document and writes it back with a backup.
    """
    result = ConfigureResult(ok=False, config_path=str(config_path))
    try:
        if area not in ("models", "key", "channel"):
            raise ValueError("area must be one of: models, key, channel")
        config = Path(config_path).expanduser().resolve()
        if not config.is_file():
            raise ValueError(f"config file not found: {config}; run `leo onboard` first")
        data = _config_data(config)
        models_cfg = data.get("models") if isinstance(data.get("models"), dict) else None
        env_target = Path(env_file) if env_file else default_env_file()
        result.env_file = str(env_target)
        updates: dict[str, str] = {}

        def credential(name: str) -> str:
            return (
                os.getenv(name) or load_env_file(env_target).get(name) or ""
            ).strip()

        if area == "models":
            if models_cfg is None:
                raise ValueError("no models configured; run `leo onboard` first")
            providers = models_cfg.get("providers")
            if not isinstance(providers, dict) or not providers:
                raise ValueError("no model providers configured; run `leo onboard` first")
            default_slot = str(models_cfg.get("default") or "").strip()
            base = providers.get(default_slot)
            if not isinstance(base, dict):
                raise ValueError(
                    f"default provider slot {default_slot!r} is not configured"
                )
            changed = False
            if model is not None:
                value = str(model).strip()
                if not value:
                    raise ValueError("model id must not be empty")
                base["model"] = value
                changed = True
                result.steps.append(_step("model", f"{default_slot}={value}"))
            if clear_fallback:
                models_cfg["fallback"] = None
                changed = True
                result.steps.append(_step("fallback", "cleared"))
            base_env = str(base.get("api_key_env") or "") or None
            base_key = credential(base_env) if base_env else ""
            values = [str(item).strip() for item in fallbacks if str(item).strip()]
            if base_env and not base_key and (values or vision_model is not None):
                # A new tier would get a derived env name with no value, and
                # doctor would flag the slot as broken. Refuse like the wizard.
                raise ValueError(
                    f"no key value for {base_env}: export it or run `leo onboard` "
                    "before adding a fallback or vision slot"
                )
            if values:
                for index, value in enumerate(values, start=1):
                    slot = f"{default_slot}-fallback-{index}"
                    entry = _slot_copy(base, value)
                    # R6: a new tier gets its own env name and the primary
                    # value, so it can be rotated independently later.
                    slot_env = _tier_env(base_env, f"fallback_{index}")
                    if slot_env:
                        entry["api_key_env"] = slot_env
                        if base_key:
                            updates[slot_env] = base_key
                    providers[slot] = entry
                models_cfg["fallback"] = f"{default_slot}-fallback-1"
                changed = True
                detail = f"{values[0]} via {default_slot}-fallback-1"
                if len(values) > 1:
                    detail += (
                        f"; {len(values) - 1} extra slot(s) configured but not routed"
                    )
                result.steps.append(_step("fallback", detail))
            if vision_model is not None:
                value = str(vision_model).strip()
                if not value:
                    raise ValueError("vision model id must not be empty")
                slot = f"{default_slot}-vision"
                caps = list(base.get("capabilities") or [])
                if "vision" not in caps:
                    caps.append("vision")
                entry = _slot_copy(base, value, capabilities=caps)
                vision_env = _tier_env(base_env, "vision")
                if vision_env:
                    entry["api_key_env"] = vision_env
                    if base_key:
                        updates[vision_env] = base_key
                providers[slot] = entry
                vision_cfg = models_cfg.setdefault("vision", {})
                if not isinstance(vision_cfg, dict):
                    raise ValueError("models.vision must be a mapping")
                vision_cfg["enabled"] = True
                vision_cfg["provider"] = slot
                changed = True
                result.steps.append(_step("vision", f"{value} via {slot}"))
            if not changed:
                raise ValueError("no model change requested")

        elif area == "key":
            if models_cfg is None:
                raise ValueError("no models configured; run `leo onboard` first")
            providers = models_cfg.get("providers")
            if not isinstance(providers, dict):
                raise ValueError("no model providers configured; run `leo onboard` first")
            slot = str(provider or "").strip()
            if not slot:
                raise ValueError("--provider is required to change a key")
            entry = providers.get(slot)
            if not isinstance(entry, dict):
                raise ValueError(
                    f"unknown provider slot {slot!r}; choose one of: "
                    f"{', '.join(sorted(providers))}"
                )
            env_name = str(key_env or entry.get("api_key_env") or "").strip()
            if not env_name:
                raise ValueError(f"{slot} has no api_key_env; pass --key-env NAME")
            if not _ENV_NAME.match(env_name):
                raise ValueError(
                    "api_key_env must be an environment-variable NAME like "
                    f"{re.sub(r'[^A-Z0-9]+', '_', slot.upper())}_API_KEY"
                )
            if key_env and key_env != entry.get("api_key_env"):
                entry["api_key_env"] = env_name
            value = str(key).strip() if key is not None else ""
            if not value:
                value = credential(env_name)
            if not value:
                raise ValueError(f"no key value: pass --key or export {env_name}")
            updates[env_name] = value
            result.steps.append(_step("key", f"{slot} uses {env_name}; value hidden"))

        else:
            add = _channel_list([str(item) for item in add_channels])
            remove = [str(item).strip().lower() for item in remove_channels if str(item).strip()]
            for name in remove:
                if name not in _CHANNELS:
                    raise ValueError(
                        f"unknown channel {name!r}; choose from: {', '.join(_CHANNELS)}"
                    )
            if not add and not remove:
                raise ValueError("no channel change requested")
            channels_cfg = data.setdefault("channels", {})
            if not isinstance(channels_cfg, dict):
                raise ValueError("channels config must be a mapping")
            policies = channels_cfg.setdefault("policies", {})
            if not isinstance(policies, dict):
                raise ValueError("channels.policies must be a mapping")
            owners_cfg = channel_owners or {}
            for name in add:
                if name == "telegram" and not credential("TELEGRAM_BOT_TOKEN"):
                    raise ValueError(
                        "telegram needs TELEGRAM_BOT_TOKEN; run `leo onboard --channel telegram`"
                    )
                if name == "whatsapp" and (
                    not credential("WHATSAPP_CLOUD_TOKEN")
                    or not credential("WHATSAPP_PHONE_NUMBER_ID")
                ):
                    raise ValueError(
                        "whatsapp needs WHATSAPP_CLOUD_TOKEN and "
                        "WHATSAPP_PHONE_NUMBER_ID; run `leo onboard --channel whatsapp`"
                    )
                existing = policies.get(name)
                existing = existing if isinstance(existing, dict) else {}
                owners = _owners(owners_cfg.get(name) or []) or _owners(
                    existing.get("allow") or []
                )
                if not owners:
                    raise ValueError(f"{name} needs an allowlist; pass --{name}-owner")
                policies[name] = {"mode": "allowlist", "allow": owners}
                result.steps.append(
                    _step("channel", f"{name} enabled (allowlist={len(owners)})")
                )
            for name in remove:
                if policies.pop(name, None) is not None:
                    result.steps.append(_step("channel", f"{name} disabled"))
                else:
                    result.steps.append(_step("channel", f"{name} was not configured"))

        Settings.model_validate(data)
        rendered = yaml.safe_dump(data, sort_keys=False, allow_unicode=True)
        for secret in updates.values():
            if secret and secret in rendered:
                raise ValueError("refusing to write a credential value into the YAML config")
        _write_config(config, data, backup_suffix=".bak-configure")
        if updates:
            write_env_file(env_target, updates)
        result.ok = True
        return result
    except (ValueError, OSError, yaml.YAMLError) as exc:
        result.error = str(exc)
        return result


_UNIT = """[Unit]
Description=LEO local service
After=network-online.target

StartLimitIntervalSec=120
StartLimitBurst=5

[Service]
Type=simple
WorkingDirectory={repo}
EnvironmentFile=-{env_file}
Environment=LEO_CONFIG={config}
ExecStart={python} -m leo.interfaces.cli serve --host 127.0.0.1 --port 8765
Restart=on-failure
RestartPreventExitStatus=78
RestartSec=3

[Install]
WantedBy=default.target
"""


def _python_executable(repo_dir: Path) -> str:
    local = repo_dir / ".venv" / "bin" / "python"
    if local.is_file():
        return str(local)
    if sys.platform == "win32":
        local = repo_dir / ".venv" / "Scripts" / "python.exe"
        if local.is_file():
            return str(local)
    return sys.executable


def install_service(
    *,
    repo_dir: Path,
    env_file: Path,
    config_path: Path,
    run: Callable[..., subprocess.CompletedProcess[str]] | None = None,
) -> dict[str, Any]:
    """Install an auto-start service without sudo (user systemd / LaunchAgent)."""
    runner = run or subprocess.run
    repo = Path(repo_dir).resolve()
    env = Path(env_file).expanduser().resolve()
    config = Path(config_path).expanduser().resolve()
    python = _python_executable(repo)

    def execute(*args: str, optional: bool = False) -> str:
        completed = runner(list(args), capture_output=True, text=True, check=False)
        if completed.returncode and not optional:
            raise RuntimeError(
                f"{' '.join(args[:2])} failed (exit {completed.returncode})"
            )
        return str(getattr(completed, "stderr", "") or "").strip()

    try:
        if sys.platform.startswith("linux"):
            unit_dir = Path.home() / ".config" / "systemd" / "user"
            unit_dir.mkdir(parents=True, exist_ok=True)
            unit = unit_dir / "leo.service"
            unit.write_text(
                _UNIT.format(repo=repo, env_file=env, config=config, python=python),
                encoding="utf-8",
            )
            execute("systemctl", "--user", "daemon-reload", optional=True)
            execute("systemctl", "--user", "enable", "--now", "leo.service")
            detail = "systemd user service enabled (leo.service)"
        elif sys.platform == "darwin":
            import plistlib

            from .macos_bundle import ensure_macos_launcher_bundle

            home = Path.home()
            wrapper = home / ".config" / "leo" / "serve.sh"
            wrapper.parent.mkdir(parents=True, exist_ok=True)
            wrapper.write_text(
                "#!/bin/sh\n"
                f'. "{env}"\n'
                f'cd "{repo}" || exit 1\n'
                f'exec "{python}" -m leo.interfaces.cli serve '
                '--host 127.0.0.1 --port 8765\n',
                encoding="utf-8",
            )
            wrapper.chmod(0o700)
            logs = home / ".config" / "leo" / "logs"
            logs.mkdir(parents=True, exist_ok=True)
            bundle = ensure_macos_launcher_bundle(home=home, run=runner)
            if bundle.ok and bundle.executable_path is not None:
                program_args = [str(bundle.executable_path), "/bin/sh", str(wrapper)]
                detail = f"LaunchAgent installed (com.leo.agent via {bundle.bundle_path})"
            else:
                program_args = ["/bin/sh", str(wrapper)]
                note = f"; {bundle.detail}" if bundle.detail else ""
                detail = f"LaunchAgent installed (com.leo.agent{note})"
            plist = home / "Library" / "LaunchAgents" / "com.leo.agent.plist"
            plist.parent.mkdir(parents=True, exist_ok=True)
            plist_payload = {
                "Label": "com.leo.agent",
                "ProgramArguments": program_args,
                "RunAtLoad": True,
                "KeepAlive": True,
                "StandardOutPath": str(logs / "serve.log"),
                "StandardErrorPath": str(logs / "serve.err.log"),
            }
            plist.write_bytes(plistlib.dumps(plist_payload, fmt=plistlib.FMT_XML, sort_keys=False))
            uid = os.getuid()
            execute("launchctl", "bootout", f"gui/{uid}", str(plist), optional=True)
            execute("launchctl", "bootstrap", f"gui/{uid}", str(plist))
        else:
            # Windows uses the task scheduler / manual run; the wizard must not
            # fail just because there is no systemd or launchd here.
            return {
                "ok": True,
                "detail": f"no systemd/LaunchAgent on {sys.platform}; start with `leo serve`",
            }
        return {"ok": True, "detail": detail}
    except (OSError, RuntimeError) as exc:
        return {"ok": False, "detail": str(exc)}


def service_status(
    run: Callable[..., subprocess.CompletedProcess[str]] | None = None,
) -> dict[str, Any]:
    """Report whether the installed service is currently active."""
    runner = run or subprocess.run
    if sys.platform.startswith("linux"):
        unit = Path.home() / ".config" / "systemd" / "user" / "leo.service"
        if not unit.is_file():
            return {
                "ok": False, "active": False,
                "detail": "no service unit installed; run `leo onboard` to install it",
            }
        completed = runner(
            ["systemctl", "--user", "is-active", "leo.service"],
            capture_output=True, text=True, check=False,
        )
        active = completed.returncode == 0 and "active" in str(completed.stdout)
        return {"ok": active, "active": active, "detail": "leo.service"}
    if sys.platform == "darwin":
        plist = Path.home() / "Library" / "LaunchAgents" / "com.leo.agent.plist"
        if not plist.is_file():
            return {
                "ok": False, "active": False,
                "detail": "no LaunchAgent installed; run `leo onboard` to install it",
            }
        completed = runner(
            ["launchctl", "list", "com.leo.agent"],
            capture_output=True, text=True, check=False,
        )
        active = completed.returncode == 0 and "com.leo.agent" in str(completed.stdout)
        return {"ok": active, "active": active, "detail": "com.leo.agent"}
    return {
        "ok": True, "active": True,
        "detail": f"no local service manager on {sys.platform}; not applicable",
    }


def restart_service(
    run: Callable[..., subprocess.CompletedProcess[str]] | None = None,
) -> dict[str, Any]:
    """Safe repair for a stopped service: restart, do not reinstall."""
    runner = run or subprocess.run
    if sys.platform.startswith("linux"):
        completed = runner(
            ["systemctl", "--user", "restart", "leo.service"],
            capture_output=True, text=True, check=False,
        )
    elif sys.platform == "darwin":
        completed = runner(
            ["launchctl", "kickstart", "-k", f"gui/{os.getuid()}/com.leo.agent"],
            capture_output=True, text=True, check=False,
        )
    else:
        return {"ok": True, "detail": f"no local service manager on {sys.platform}; not applicable"}
    return {
        "ok": completed.returncode == 0,
        "detail": f"service restart exit {completed.returncode}",
    }
