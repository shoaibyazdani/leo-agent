"""Functional command-line interface for LEO."""

from __future__ import annotations

import asyncio
import json
import os
from contextlib import ExitStack, contextmanager
from functools import partial
from time import sleep as _sleep
from typing import Any, Callable, Iterator

import typer
from rich.console import Console
from rich.table import Table

from ..config import DEFAULT_TURN_CONCURRENCY, MAX_TURN_CONCURRENCY, Settings
from ..contracts import MemoryCategory, MemoryKind, TaskStatus
from ..core import LeoApp
from .prompt import select as select_option

cli = typer.Typer(name="leo", help="LEO autonomous agent platform", no_args_is_help=False)
task_app = typer.Typer(help="Durable task management")
skill_app = typer.Typer(help="Native skills")
memory_app = typer.Typer(help="Persistent memory")
approval_app = typer.Typer(help="High-risk action approvals")
grants_app = typer.Typer(help="Session and workspace approval grants")
approval_app.add_typer(grants_app, name="grants")
model_app = typer.Typer(help="Model providers and usage")
agent_app = typer.Typer(help="Specialized agents")
service_app = typer.Typer(help="Inspect and restart the LEO service", no_args_is_help=True)
whatsapp_app = typer.Typer(help="WhatsApp device linking", no_args_is_help=True)
maintenance_app = typer.Typer(help="Durable-state housekeeping", no_args_is_help=True)
computer_app = typer.Typer(help="Desktop computer operator", no_args_is_help=True)
cli.add_typer(task_app, name="task")
cli.add_typer(skill_app, name="skill")
cli.add_typer(memory_app, name="memory")
cli.add_typer(approval_app, name="approval")
cli.add_typer(model_app, name="model")
cli.add_typer(agent_app, name="agent")
cli.add_typer(service_app, name="service")
cli.add_typer(whatsapp_app, name="whatsapp")
cli.add_typer(maintenance_app, name="maintenance")
cli.add_typer(computer_app, name="computer")

console = Console()
_state: dict[str, Any] = {}


def _model_presets() -> dict[str, Any]:
    from ..models.presets import PRESETS

    items = dict(PRESETS)
    # Show the friendly aliases next to the canonical provider; _resolve_preset
    # normalizes them back, so no duplicate provider is written.
    if "opencode-go" in items:
        items.setdefault("opencode", items["opencode-go"])
        items.setdefault("go", items["opencode-go"])
    return items


def _pick_provider(current: str | None = None) -> str:
    """Flat provider picker, like Hermes' ``hermes model``.

    Rows follow ``PROVIDER_ORDER`` with a one-line description; a vendor with
    sibling endpoints folds into one drill-in row. ``current`` is marked and
    pre-selected. Returns "" when the operator escapes the top level.
    """
    from ..models.presets import (
        PROVIDER_DESCRIPTIONS,
        PROVIDER_GROUPS,
        PROVIDER_ORDER,
        provider_label,
    )

    slug_group = {m: g for g, _l, _d, members in PROVIDER_GROUPS for m in members}
    group_info = {g: (label, desc, members) for g, label, desc, members in PROVIDER_GROUPS}
    # Rows: (key, display label, members). A group appears at its first member.
    rows: list[tuple[str, str, tuple[str, ...]]] = []
    emitted: set[str] = set()
    for slug in PROVIDER_ORDER:
        group = slug_group.get(slug)
        if not group:
            rows.append((slug, provider_label(slug), ()))
            continue
        if group in emitted:
            continue
        emitted.add(group)
        label, _desc, members = group_info[group]
        present = tuple(m for m in members if m in PROVIDER_ORDER)
        if len(present) <= 1:
            rows.append((present[0] if present else slug, provider_label(present[0] if present else slug), ()))
        else:
            rows.append((group, label, present))

    def describe(key: str, label: str, members: tuple[str, ...]) -> str:
        desc = group_info[key][1] if members else PROVIDER_DESCRIPTIONS.get(key, "")
        return f"{label} ({desc})" if desc else label

    labels = tuple(describe(*row) for row in rows)
    default = labels[0]
    for row, label in zip(rows, labels):
        if current and (current == row[0] or current in row[2]):
            default = label
            break
    while True:
        choice = select_option("Provider (Esc: back)", labels, default, cancellable=True)
        if not choice:
            return ""  # the caller goes back one level
        key, _label, members = rows[labels.index(choice)]
        if not members:
            return key
        member_labels = tuple(
            f"{provider_label(m)} ({PROVIDER_DESCRIPTIONS[m]})"
            if PROVIDER_DESCRIPTIONS.get(m) else provider_label(m)
            for m in members
        )
        picked = select_option(
            f"{group_info[key][0]}: choose an endpoint (Esc: back)",
            member_labels,
            member_labels[members.index(current)] if current in members else member_labels[0],
            cancellable=True,
        )
        if not picked:
            default = choice  # back to the list, same row highlighted
            continue
        return members[member_labels.index(picked)]


def _settings() -> Settings:
    if "settings" not in _state:
        _state["settings"] = Settings.load()
    return _state["settings"]


def _app() -> LeoApp:
    if "app" not in _state:
        _state["app"] = LeoApp(_settings())
    return _state["app"]


def ready() -> LeoApp:
    """Return an initialized app (each CLI invocation is a fresh process)."""
    app = _app()
    asyncio.run(app.initialize())
    return app


def run(coro: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(coro(*args, **kwargs))
    # Only tests (or an embedding host) call a Typer command from inside a
    # running loop; ``asyncio.run`` refuses to nest, so drive the coroutine on
    # a private loop in a worker thread instead of failing the command.
    import concurrent.futures

    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
        return pool.submit(asyncio.run, coro(*args, **kwargs)).result()


def show(data: Any) -> None:
    console.print_json(json.dumps(data, default=str, ensure_ascii=False))


def fail(message: str, code: int = 1, **details: Any) -> None:
    """Emit a machine-readable error object and exit with a non-zero status."""
    payload: dict[str, Any] = {"ok": False, "error": message}
    payload.update(details)
    show(payload)
    raise typer.Exit(code)


def _catalog_retry_pause(seconds: float) -> None:
    # Keep progress separate from the machine-readable command result.
    typer.echo("Provider rate limited; retrying shortly.", err=True)
    _sleep(seconds)


@contextmanager
def _handle_errors(action: str) -> Iterator[None]:
    """Translate engine lookup/validation errors into JSON CLI errors."""
    try:
        yield
    except KeyError as exc:
        detail = str(exc.args[0]) if exc.args else str(exc)
        fail(f"{action}: not found ({detail})")
    except ValueError as exc:
        fail(f"{action}: {exc}")
    except PermissionError as exc:
        # e.g. a chat principal attempting to resolve its own approval gate.
        fail(f"{action}: {exc}")


def _enum(value: str, enum_type: Any, label: str) -> Any:
    """Parse an enum argument without leaking a pydantic/Enum traceback."""
    try:
        return enum_type(value)
    except ValueError:
        allowed = ", ".join(str(getattr(item, "value", item)) for item in enum_type)
        fail(f"invalid {label}: {value!r} (expected one of: {allowed})", code=2)


def _is_loopback_host(host: str) -> bool:
    """Recognize loopback addresses/names that uvicorn may bind to."""
    value = host.strip().lower()
    if value.startswith("[") and value.endswith("]"):
        value = value[1:-1]
    if value in {"localhost", "ip6-localhost", "ip6-loopback", "::1", "0:0:0:0:0:0:0:1"}:
        return True
    if value.startswith("127."):
        parts = value.split(".")
        return len(parts) == 4 and all(p.isdigit() and 0 <= int(p) <= 255 for p in parts)
    return False


@cli.command("tools-serve")
def tools_serve(
    max_risk: str = typer.Option(
        None, "--max-risk", help="highest risk tier reachable over MCP (low|medium|high)"
    ),
) -> None:
    """Serve LEO's tools as an MCP stdio server (opt-in via mcp.serve.enabled)."""
    settings = _settings()
    serve_cfg = getattr(getattr(settings, "mcp", None), "serve", None)
    if serve_cfg is None or not serve_cfg.enabled:
        fail(
            "tools serving is disabled; set mcp.serve.enabled: true in leo.yaml — "
            "anything that can spawn this command gets tool access, so it must "
            "be turned on deliberately",
            code=2,
        )
    tier = max_risk or serve_cfg.max_risk
    if tier not in ("low", "medium", "high"):
        fail("--max-risk must be low, medium or high", code=2)
    from ..contracts import RiskLevel
    from ..tools.mcp_server import serve_stdio

    app = ready()
    served = run(serve_stdio(app, max_risk=RiskLevel(tier)))
    typer.echo(f"served {served} request(s)")


@cli.command()
def acp() -> None:
    """Serve LEO over the Agent Client Protocol (ACP) on stdio, for editors."""
    app = ready()
    from ..interfaces.acp_adapter import serve_stdio

    served = run(serve_stdio(app))
    typer.echo(f"served {served} request(s)")


def _reraise_config_error(error: BaseException) -> Callable[[], Settings]:
    """Bind a caught config exception immediately so a deferred check can re-raise it."""

    def _raise() -> Settings:
        raise error

    return _raise


@cli.command()
def doctor(
    as_json: bool = typer.Option(
        False, "--json", help="print the unchanged health JSON snapshot"
    ),
    fix: bool = typer.Option(False, "--fix", help="apply safe repairs and recheck"),
    security: bool = typer.Option(
        False, "--security",
        help="run the exposure probes instead of the health checks",
    ),
    config: str | None = typer.Option(None, "--config", help="config file to diagnose"),
    env_file: str | None = typer.Option(
        None, "--env-file", help="private env file that holds the key names"
    ),
) -> None:
    """Run pass/fail diagnostics; exits non-zero if any check fails."""
    if security:
        if fix:
            fail(
                "doctor --security runs read-only probes; it does not accept --fix, "
                "because a 'safe repair' of an exposure decision is the operator's call",
                code=2,
            )
        # The security branch must honor --env-file like the health branch:
        # a token stored only in the private env file would otherwise be read
        # as unset and reported as a false failure unless the launcher already
        # exported it. apply_env_file never overrides an explicit export.
        from ..doctor import format_config_error, resolve_config_path
        from ..onboarding_wizard import apply_env_file

        # Called unconditionally: with --env-file omitted it resolves the
        # default env file (LEO_ENV_FILE or ~/.config/leo/env), exactly like
        # run_diagnostics does on the health branch. A token stored only in
        # the default file must reach the probes too.
        apply_env_file(env_file)
        try:
            loaded = Settings.load(config) if config else Settings.load()
        except (ValueError, OSError) as exc:
            detail = format_config_error(exc, resolve_config_path(config))
            if as_json:
                fail(detail, code=1)
            typer.echo(f"ERROR config: {detail}")
            raise typer.Exit(1)
        _run_security_probes(loaded, as_json=as_json)
        return
    if as_json:
        # --json is the unchanged health snapshot, not the eight-row report; it
        # reads neither --config nor --env-file, so reject the combination
        # instead of silently ignoring it.
        if config or env_file:
            fail(
                "doctor --json prints the health snapshot; it does not accept "
                "--config or --env-file",
                code=2,
            )
        show(run(ready().health))
        return
    from ..doctor import run_diagnostics

    config_source: Callable[[], Settings] | None = None
    try:
        settings: Settings | None = (
            Settings.load(config) if config else Settings.load()
        )
    except (ValueError, OSError) as exc:
        settings = None
        config_source = _reraise_config_error(exc)
    results = run_diagnostics(
        settings,
        config_path=config,
        env_file=env_file,
        fix=fix,
        config_source=config_source,
    )
    for item in results:
        status = "SKIP" if item.skipped else ("PASS" if item.ok else "FAIL")
        marker = " (fixed)" if item.fixed else ""
        typer.echo(f"{status} {item.name}: {item.detail}{marker}")
    passed = sum(1 for item in results if item.ok)
    skipped = sum(1 for item in results if item.skipped)
    summary = f"{passed}/{len(results)} checks passed"
    if skipped:
        summary += f" ({skipped} skipped)"
    typer.echo(summary)
    if passed != len(results):
        raise typer.Exit(1)


@cli.command()
def onboard(
    mode: str = typer.Option("quick", "--mode", help="quick or advanced setup"),
    quick: bool = typer.Option(False, "--quick", help="alias for --mode quick"),
    advanced: bool = typer.Option(False, "--advanced", help="alias for --mode advanced"),
    provider: str | None = typer.Option(None, "--provider", help="provider preset"),
    key: str | None = typer.Option(
        None, "--key", help="API key (hidden prompt is safer; only stored in the env file)"
    ),
    key_env: str | None = typer.Option(None, "--key-env", help="env-var NAME for the key"),
    base_url: str | None = typer.Option(None, "--base-url", help="override the preset endpoint"),
    model: str | None = typer.Option(None, "--model", help="exact default model id"),
    fallback: list[str] = typer.Option([], "--fallback", help="fallback model id (repeatable)"),
    fallback_key_env: list[str] = typer.Option(
        [], "--fallback-key-env",
        help="env-var NAME for a fallback slot (aligned with --fallback)",
    ),
    fallback_key: list[str] = typer.Option(
        [], "--fallback-key",
        help="key value for the matching fallback (stored only in the env file)",
    ),
    vision_model: str | None = typer.Option(None, "--vision-model", help="vision model id"),
    vision_key_env: str | None = typer.Option(
        None, "--vision-key-env", help="env-var NAME for the vision slot"
    ),
    vision_key: str | None = typer.Option(
        None, "--vision-key", help="key value for the vision slot (stored only in the env file)"
    ),
    channel: list[str] = typer.Option(
        [], "--channel", help="telegram or whatsapp (repeatable, or 'both')"
    ),
    telegram_owner: list[str] = typer.Option(
        [], "--telegram-owner", help="allowed Telegram sender id (repeatable)"
    ),
    whatsapp_owner: list[str] = typer.Option(
        [], "--whatsapp-owner", help="allowed WhatsApp sender (repeatable)"
    ),
    no_service: bool = typer.Option(False, "--no-service", help="skip service installation"),
    skip_probe: bool = typer.Option(
        False, "--skip-probe", help="offline/lab use only: skip the live key check"
    ),
    config: str = typer.Option("leo.yaml", "--config", help="config file to update"),
    env_file: str | None = typer.Option(None, "--env-file", help="private env file for keys"),
    yes: bool = typer.Option(False, "--yes", help="accept QuickStart defaults without prompts"),
    skip_doctor: bool = typer.Option(
        False, "--skip-doctor", help="finish before diagnostics (automation only)"
    ),
) -> None:
    """Set up a provider, models, channels and a boot service, then run doctor."""
    from ..models.catalog import RATE_LIMIT_DETAIL, fetch_catalog
    from ..onboarding_wizard import (
        WizardAnswers,
        apply_env_file,
        run_wizard as run_onboard_wizard,
    )

    env_path = env_file
    env_values = apply_env_file(env_path)

    def choose(label: str, options: tuple[str, ...], default: str) -> str:
        """Arrow-key menu for enumerated choices (numbered fallback off-TTY)."""
        return select_option(label, options, default)

    requested_mode = "advanced" if advanced else ("quick" if quick else mode)
    if advanced and quick:
        fail("--quick and --advanced are mutually exclusive", code=2)
        return
    presets_ = _model_presets()
    # Menus navigate like a normal wizard: Escape in a sub-menu returns to
    # its parent, Escape at the provider list returns to the mode menu, and
    # the mode menu quits. Nothing traps the operator in a dead end.
    chosen_mode = requested_mode
    chosen_provider = provider or ""
    if not yes:
        while True:
            mode_choice = choose(
                "Setup mode (Esc: quit)", ("quick", "advanced"), requested_mode
            )
            if not mode_choice:
                console.print("Setup cancelled.")
                raise typer.Exit(0)
            chosen_mode = mode_choice
            picked = provider or _pick_provider()
            if not picked:
                continue  # back to the mode menu
            if picked == "custom":
                # A custom endpoint is whichever compatible preset is needed.
                endpoint = select_option(
                    "Endpoint type (Esc: back)",
                    ("OpenAI-compatible", "Anthropic-compatible"),
                    "OpenAI-compatible",
                    cancellable=True,
                )
                if not endpoint:
                    continue  # back to the provider list
                picked = endpoint.split()[0].lower() + "-compatible"
            chosen_provider = picked
            break
    chosen_provider = str(chosen_provider or "openrouter").strip().lower()
    template = presets_.get(chosen_provider)
    if template is None:
        fail(f"unknown provider preset: {chosen_provider}", code=2)
        return
    template_base_url = str(template.get("base_url") or "").strip()
    effective_base_url = (base_url or template_base_url).strip()
    if "base_url" in template and not template_base_url and not effective_base_url:
        if yes:
            fail(
                f"provider {chosen_provider} requires --base-url (must start with http:// or https://)",
                code=2,
            )
            return
        while True:
            entered = typer.prompt("Endpoint base URL (https://...)").strip()
            if entered.startswith(("http://", "https://")):
                effective_base_url = entered
                break
            console.print("[red]Endpoint base URL must start with http:// or https://[/red]")
    elif effective_base_url and not effective_base_url.startswith(("http://", "https://")):
        fail("--base-url must start with http:// or https://", code=2)
        return
    env_name = key_env or template.get("api_key_env")
    secret = key or (
        os.getenv(env_name) if env_name else None
    ) or (env_values.get(env_name) if env_name else None)
    if not yes and not secret and template.get("api_key_env"):
        from ..models.presets import provider_label

        secret = typer.prompt(
            f"API key for {provider_label(chosen_provider)} "
            f"(stored as {env_name}; hidden, saved only in the env file)",
            hide_input=True,
        )
    chosen_model = model
    chosen_fallbacks = list(fallback)
    chosen_vision = vision_model
    if not yes and not chosen_model:
        headers = dict(template.get("extra_headers") or {})
        for header, var_name in (template.get("extra_header_env") or {}).items():
            header_value = os.getenv(var_name) or env_values.get(var_name)
            if header_value:
                headers[header] = header_value
        listed = fetch_catalog(
            effective_base_url, api_key=secret,
            kind=str(template.get("kind") or "openai-compatible"),
            extra_headers=headers or None,
            sleep=_catalog_retry_pause,
        )
        if not listed.ok and listed.detail == RATE_LIMIT_DETAIL:
            fail(f"onboarding failed: {listed.detail}")
        if listed.ok and listed.models:
            # The whole catalog is offered (the selector windows long lists);
            # slicing it here silently hid every model after the first 20.
            catalog = tuple(listed.models)
            chosen_model = select_option("Default model", catalog, catalog[0])
            remaining = [item for item in catalog if item not in chosen_fallbacks]
            while remaining:
                fallback_choice = select_option(
                    "Fallback model (done to finish)", ("done", *remaining), "done"
                )
                if fallback_choice == "done":
                    break
                chosen_fallbacks.append(fallback_choice)
                remaining.remove(fallback_choice)
            no_vision = "none (use default)"
            vision_choice = select_option("Vision model", (no_vision, *catalog), no_vision)
            # Compare the sentinel exactly: a model id may start with "none".
            chosen_vision = None if vision_choice == no_vision else vision_choice

    selected_channels = list(channel)
    if not yes and not selected_channels:
        raw = select_option("Channels", ("none", "telegram", "whatsapp", "both"), "none")
        selected_channels = [] if raw == "none" else [raw]
    owners = {
        "telegram": list(telegram_owner),
        "whatsapp": list(whatsapp_owner),
    }
    telegram_token = os.getenv("TELEGRAM_BOT_TOKEN") or env_values.get("TELEGRAM_BOT_TOKEN")
    whatsapp_token = os.getenv("WHATSAPP_CLOUD_TOKEN") or env_values.get("WHATSAPP_CLOUD_TOKEN")
    phone_id = os.getenv("WHATSAPP_PHONE_NUMBER_ID") or env_values.get("WHATSAPP_PHONE_NUMBER_ID")
    if not yes:
        if "telegram" in selected_channels or "both" in selected_channels:
            telegram_token = telegram_token or typer.prompt(
                "Telegram bot token (hidden)", hide_input=True
            )
            if not owners["telegram"]:
                raw = typer.prompt("Allowed Telegram sender ids (comma-separated)")
                owners["telegram"] = [x.strip() for x in raw.split(",") if x.strip()]
        if "whatsapp" in selected_channels or "both" in selected_channels:
            whatsapp_token = whatsapp_token or typer.prompt(
                "WhatsApp cloud token (hidden)", hide_input=True
            )
            phone_id = phone_id or typer.prompt("WhatsApp phone number id")
            if not owners["whatsapp"]:
                raw = typer.prompt("Allowed WhatsApp senders (comma-separated)")
                owners["whatsapp"] = [x.strip() for x in raw.split(",") if x.strip()]

    answers = WizardAnswers(
        mode=chosen_mode,
        preset=chosen_provider,
        api_key=secret,
        api_key_env=key_env,
        base_url=effective_base_url if (base_url or not template_base_url) else None,
        model=chosen_model,
        fallback_models=chosen_fallbacks,
        fallback_key_envs=list(fallback_key_env),
        fallback_keys=list(fallback_key),
        vision_model=chosen_vision,
        vision_key_env=vision_key_env,
        vision_key=vision_key,
        channels=selected_channels,
        channel_owners=owners,
        telegram_token=telegram_token,
        whatsapp_token=whatsapp_token,
        whatsapp_phone_id=phone_id,
        install_service=not no_service,
        skip_probe=skip_probe,
    )
    result = run_onboard_wizard(
        answers,
        config_path=config,
        env_file=env_path,
        catalog=partial(fetch_catalog, sleep=_catalog_retry_pause),
    )
    if not result.ok:
        fail(f"onboarding failed: {result.error}")
        return
    show(result.as_dict())
    if not skip_doctor:
        # Finish on the same config and env file the wizard just wrote, so a
        # custom --env-file cannot end in a bogus keys FAIL row.
        doctor(config=config, env_file=env_path)


@cli.command("configure")
def configure_cmd(
    model: str | None = typer.Option(
        None, "--model", help="set the default provider's model id"
    ),
    fallback: list[str] = typer.Option(
        [], "--fallback", help="fallback model id (repeatable; the first is routed)"
    ),
    clear_fallback: bool = typer.Option(
        False, "--clear-fallback", help="remove fallback routing"
    ),
    vision_model: str | None = typer.Option(
        None, "--vision-model", help="set the vision slot's model id"
    ),
    provider: str | None = typer.Option(
        None, "--provider", help="provider slot whose key changes"
    ),
    key: str | None = typer.Option(
        None, "--key", help="new key value (hidden prompt is safer; stored only in the env file)"
    ),
    key_env: str | None = typer.Option(
        None, "--key-env", help="env-var NAME for the key (per-slot keys)"
    ),
    channel: list[str] = typer.Option(
        [], "--channel", help="enable telegram or whatsapp"
    ),
    remove_channel: list[str] = typer.Option(
        [], "--remove-channel", help="disable telegram or whatsapp"
    ),
    telegram_owner: list[str] = typer.Option(
        [], "--telegram-owner", help="allowed Telegram sender id (repeatable)"
    ),
    whatsapp_owner: list[str] = typer.Option(
        [], "--whatsapp-owner", help="allowed WhatsApp sender (repeatable)"
    ),
    config: str = typer.Option("leo.yaml", "--config", help="config file to update"),
    env_file: str | None = typer.Option(None, "--env-file", help="private env file for keys"),
) -> None:
    """Change one thing — models, a key, or a channel — without the full wizard."""
    from ..onboarding_wizard import configure as configure_setup

    model_change = bool(model or fallback or clear_fallback or vision_model)
    key_change = bool(provider or key or key_env)
    channel_change = bool(channel or remove_channel)
    if sum((model_change, key_change, channel_change)) != 1:
        fail(
            "configure changes one area at a time: pass model/fallback/vision flags, "
            "or --provider/--key/--key-env, or --channel/--remove-channel",
            code=2,
        )
    area = "models" if model_change else ("key" if key_change else "channel")
    result = configure_setup(
        area=area,
        config_path=config,
        env_file=env_file,
        model=model,
        fallbacks=fallback,
        clear_fallback=clear_fallback,
        vision_model=vision_model,
        provider=provider,
        key=key,
        key_env=key_env,
        add_channels=channel,
        remove_channels=remove_channel,
        channel_owners={
            "telegram": list(telegram_owner),
            "whatsapp": list(whatsapp_owner),
        },
    )
    if not result.ok:
        fail(f"configure: {result.error}")
        return
    show(result.as_dict())


@cli.command()
def ask(
    message: str,
    channel: str = "cli",
    conversation: str | None = None,
    no_memory_recall: bool = typer.Option(
        False, "--no-memory-recall",
        help="Skip automatic memory recall for this one request (nothing stored changes)",
    ),
) -> None:
    """Send a message to LEO."""
    if not message.strip():
        fail("message must not be empty", code=2)
    show(run(
        _app().ask, message, channel=channel, conversation_id=conversation,
        memory_recall=False if no_memory_recall else None,
    ))


def _start_chat(
    conversation: str | None, *, ink: bool = False, url: str | None = None
) -> None:
    if ink:
        from ..tui.ink import launch_ink

        settings = _settings()
        code = launch_ink(
            conversation,
            url=url,
            model=str(getattr(settings.models, "default", "") or ""),
            provider=str(getattr(settings.models, "provider", "") or ""),
        )
        if code is not None:
            raise typer.Exit(code)
        # Unavailable: keep the Tier-1 surface as the documented fallback.

    from .tui import run_tui

    # Set before ready(): configure_logging runs during app init and mutes
    # the console handler while the TUI owns the terminal.
    os.environ["LEO_TUI"] = "1"
    try:
        raise typer.Exit(run_tui(ready(), conversation))
    finally:
        os.environ.pop("LEO_TUI", None)


@cli.command("chat")
def chat(conversation: str | None = typer.Option(
    None, "--conversation", "-c", help="resume this conversation id (default: new)")
) -> None:
    """Interactive terminal chat — streaming replies, tools and approvals."""
    _start_chat(conversation)


@cli.command("tui")
def tui(
    conversation: str | None = typer.Option(
        None, "--conversation", "-c", help="resume this conversation id (default: new)"),
    ink: bool = typer.Option(
        False, "--ink", help="launch the full-screen Node/Ink frontend when built"),
    url: str | None = typer.Option(
        None, "--url", help="LEO API base URL for the Ink frontend"),
) -> None:
    """Terminal chat; ``--ink`` opens the Tier-2 full-screen frontend."""
    _start_chat(conversation, ink=ink, url=url)


@contextmanager
def _service_slot(role: str) -> Iterator[None]:
    """One owner per DB and role. OS locks release even after a crash."""
    from pathlib import Path

    from filelock import FileLock, Timeout

    database = Path(os.getenv("LEO_DB_PATH") or _settings().db_path).expanduser().resolve()
    database.parent.mkdir(parents=True, exist_ok=True)
    lock = FileLock(f"{database}.{role}.lock")
    try:
        lock.acquire(timeout=0)
    except Timeout:
        if os.getenv("INVOCATION_ID"):
            typer.echo(f"Another LEO {role} process already owns this database.", err=True)
            raise typer.Exit(code=78) from None
        raise typer.BadParameter(
            f"Another LEO {role} process already owns this database. "
            "Restart its service or use serve --no-inbound for a separate dashboard."
        ) from None
    try:
        yield
    finally:
        lock.release()


@cli.command()
def serve(
    host: str | None = None,
    port: int | None = None,
    worker: bool = typer.Option(False, "--worker", help="Answer turns claimed from a gateway"),
    no_inbound: bool = typer.Option(
        False, "--no-inbound",
        help="Serve the API/dashboard but leave polling to a gateway process",
    ),
    gateway_url: str | None = typer.Option(None, "--gateway-url", help="Gateway base URL"),
    once: bool = typer.Option(False, "--once", help="Answer one turn and exit"),
    concurrency: int | None = typer.Option(
        None, "--concurrency", min=1, max=MAX_TURN_CONCURRENCY,
        help=(
            f"Worker turns answered in parallel; default from leo.yaml "
            f"server.concurrency ({DEFAULT_TURN_CONCURRENCY}). "
            "1 restores the serial drain. Single-process servers use leo.yaml."
        ),
    ),
    turn_max_seconds: float = typer.Option(
        1800.0, "--turn-max-seconds",
        help="Stop the turn after this long (a tool-heavy turn legitimately runs long)",
    ),
) -> None:
    """Start the local HTTP API and web dashboard, or run as a gateway worker."""
    import uvicorn

    if worker:
        effective_concurrency = (
            concurrency if concurrency is not None else _settings().server.concurrency
        )
        with _service_slot("worker"):
            _serve_worker(gateway_url or os.getenv("LEO_GATEWAY_URL"), once=once,
                          concurrency=effective_concurrency, turn_max_seconds=turn_max_seconds)
        return

    settings = _settings()
    effective_host = (host or settings.server.host).strip()
    if not _is_loopback_host(effective_host):
        token = os.getenv("LEO_API_TOKEN")
        if not token or not token.strip():
            raise typer.BadParameter(
                "refusing a non-loopback bind without LEO_API_TOKEN; set it before exposing the API"
            )
    effective_port = port if port is not None else settings.server.port
    if not 1 <= effective_port <= 65535:
        fail(f"invalid port: {effective_port} (expected 1-65535)", code=2)
    if no_inbound:
        # uvicorn imports the module-level app, so the switch travels by env.
        os.environ["LEO_DISABLE_INBOUND"] = "1"
    disabled = os.getenv("LEO_DISABLE_INBOUND", "").strip().lower() in {"1", "true", "yes", "on"}
    with ExitStack() as stack:
        if disabled:
            stack.enter_context(_service_slot("dashboard"))
        else:
            # Standalone serve owns both polling and command execution.
            stack.enter_context(_service_slot("inbound"))
            stack.enter_context(_service_slot("worker"))
        uvicorn.run(
            "leo.interfaces.api:api",
            host=effective_host,
            port=effective_port,
            log_level="info",
        )


def _serve_worker(url: str | None, *, once: bool = False,
                  concurrency: int = DEFAULT_TURN_CONCURRENCY,
                  turn_max_seconds: float = 1800.0) -> None:
    """Run the brain against a gateway instead of owning the channels."""
    import asyncio

    if not url:
        raise typer.BadParameter(
            "worker mode needs a gateway: pass --gateway-url or set LEO_GATEWAY_URL"
        )
    from ..gateway.worker import GatewayClientError, run_worker

    try:
        answered = asyncio.run(run_worker(url, once=once, concurrency=concurrency,
                                          turn_max_seconds=turn_max_seconds))
    except GatewayClientError as exc:
        fail(str(exc), code=2)
        return
    typer.echo(f"worker stopped after answering {answered} turn(s)")


gateway_app = typer.Typer(help="Run LEO as a transport gateway")
cli.add_typer(gateway_app, name="gateway")


@gateway_app.command("run")
def gateway_run(
    host: str = typer.Option("127.0.0.1", help="bind address (loopback by default)"),
    port: int = typer.Option(8766, help="bind port"),
) -> None:
    """Run the gateway: channel adapters, durable queue, local API."""
    if not 1 <= port <= 65535:
        fail(f"invalid port: {port} (expected 1-65535)", code=2)
    _require_loopback(host)
    from ..gateway.server import run_gateway

    with _service_slot("inbound"):
        run_gateway(host=host, port=port)


@gateway_app.command("attach")
def gateway_attach(
    url: str = typer.Option("http://127.0.0.1:8766", help="gateway base URL"),
    ttl: int = typer.Option(300, help="ticket lifetime in seconds"),
) -> None:
    """Mint a single-use attach ticket for a worker (needs the master token)."""
    import asyncio

    import httpx

    async def _mint() -> dict:
        from ..gateway.worker import GatewayClientError, resolve_token

        try:
            bearer = resolve_token()
        except GatewayClientError as exc:
            fail(str(exc), code=2)
            raise SystemExit(2)
        async with httpx.AsyncClient(base_url=url.rstrip("/"),
                                     headers={"Authorization": f"Bearer {bearer}"},
                                     timeout=httpx.Timeout(20.0, connect=5.0),
                                     trust_env=False) as http:
            response = await http.post("/v1/attach", params={"ttl_seconds": ttl})
        if response.status_code != 200:
            raise RuntimeError(f"attach failed: HTTP {response.status_code}")
        return response.json()

    try:
        minted = asyncio.run(_mint())
    except RuntimeError as exc:
        fail(str(exc), code=1)
        return
    typer.echo(f"ticket:  {minted['ticket']}")
    typer.echo(f"expires: {minted['expires_at']}")
    typer.echo("")
    typer.echo("Give it to one worker, then it is spent:")
    typer.echo(f"  LEO_GATEWAY_TICKET={minted['ticket']} leo serve --worker --gateway-url {url}")


@gateway_app.command("install")
def gateway_install(
    dry_run: bool = typer.Option(False, "--dry-run", help="print the unit, write nothing"),
) -> None:
    """Write the gateway's systemd unit from the shipped template."""
    import shutil
    from pathlib import Path

    template = Path(__file__).resolve().parents[2] / "deploy" / "leo-gateway@.service"
    if not template.exists():
        fail(f"unit template missing: {template}", code=2)
        return
    unit_text = template.read_text()
    target = Path("/etc/systemd/system/leo-gateway@.service")
    if dry_run:
        typer.echo(unit_text)
        return
    if not os.access("/etc/systemd/system", os.W_OK):
        fail("writing the unit needs root: re-run with sudo", code=2)
        return
    shutil.copyfile(template, target)
    typer.echo(f"wrote {target}")
    typer.echo("then: systemctl daemon-reload && systemctl enable --now "
               f"leo-gateway@{os.getenv('USER') or 'root'}.service")


@gateway_app.command("list")
def gateway_list() -> None:
    """Show this home's gateway, whether it is up, and any live sessions."""
    import asyncio
    import json as _json

    import httpx

    from .. import db as _db
    from ..gateway.store import GatewayStore

    home = os.getenv("LEO_HOME") or os.path.expanduser("~/.config/leo")
    url = os.getenv("LEO_GATEWAY_URL") or "http://127.0.0.1:8766"
    typer.echo(f"home:    {home}")
    typer.echo(f"gateway: {url}")

    async def _health() -> dict | None:
        from ..gateway.worker import GatewayClientError, resolve_token

        try:
            bearer = resolve_token()
        except GatewayClientError:
            return None
        async with httpx.AsyncClient(base_url=url, headers={"Authorization": f"Bearer {bearer}"},
                                     timeout=httpx.Timeout(10.0, connect=3.0),
                                     trust_env=False) as http:
            response = await http.get("/health")
        return response.json() if response.status_code == 200 else None

    try:
        health = asyncio.run(_health())
    except Exception:
        health = None
    if health is None:
        typer.echo("state:   unreachable (or no token)")
        return
    typer.echo(f"state:   up · pid {health.get('pid')}")
    typer.echo(f"queue:   {health.get('queue')}")
    typer.echo(f"cursor:  {health.get('cursors')}")
    typer.echo(f"sessions:{_json.dumps(health.get('sessions') or {}, sort_keys=True)}")


@gateway_app.command("status")
def gateway_status(as_json: bool = typer.Option(False, "--json")) -> None:
    """Show queue depth, channel cursors and heartbeats without a server."""
    import asyncio
    import json as _json

    from .. import db as _db
    from ..gateway.store import GatewayStore

    settings = _settings()

    async def _stats() -> dict:
        if _db.database_path_configured():
            await _db.initialize()
        else:
            await _db.initialize(settings.db_path)
        return await GatewayStore().stats()

    stats = asyncio.run(_stats())
    if as_json:
        typer.echo(_json.dumps(stats, indent=2, sort_keys=True))
        return
    queue = stats.get("queue") or {}
    typer.echo("queue: " + (", ".join(f"{k}={v}" for k, v in sorted(queue.items())) or "empty"))
    for channel, value in sorted((stats.get("cursors") or {}).items()):
        typer.echo(f"cursor {channel}: {value}")
    for channel, beat in sorted((stats.get("heartbeats") or {}).items()):
        typer.echo(f"heartbeat {channel}: pid={beat.get('pid')} at {beat.get('beat_at')}")


def _require_loopback(host: str) -> None:
    if not _is_loopback_host(host):
        fail(f"refusing to bind the gateway to {host}; it must stay on loopback", code=2)


@cli.command("init")
def init_project() -> None:
    """Initialize data directories and database."""
    app = ready()
    show({"initialized": True, "db": str(app.settings.db_path)})


@task_app.command("create")
def task_create(objective: str, agent: str | None = None) -> None:
    if not objective.strip():
        fail("objective must not be empty", code=2)
    with _handle_errors("task create"):
        task = run(ready().tasks.create, objective, owner_agent=agent)
    show(task.model_dump(mode="json"))


@task_app.command("list")
def task_list(status: str | None = None) -> None:
    status_value = _enum(status, TaskStatus, "status") if status is not None else None
    show([t.model_dump(mode="json") for t in run(lambda: ready().tasks.list(status=status_value))])


@task_app.command("show")
def task_show(task_id: str) -> None:
    with _handle_errors("task show"):
        task = run(ready().tasks.get, task_id)
    if not task:
        fail(f"task not found: {task_id}")
    show(task.model_dump(mode="json"))


@task_app.command("receipt")
def task_receipt(
    task_id: str,
    as_json: bool = typer.Option(False, "--json", help="stable machine-readable receipt"),
    conversation: str | None = typer.Option(
        None, "--conversation", help="authorize memory references for this chat"
    ),
) -> None:
    """One consistent receipt: outcome, evidence, elapsed, usage, open actions, memory refs."""
    from ..tasks.receipt import collect_task_receipt, render_task_receipt

    async def _collect() -> dict:
        app = ready()
        return await collect_task_receipt(
            task_id,
            engine=app.tasks,
            memory=app.memory,
            permissions=app.permissions,
            conversation_id=conversation,
        )

    with _handle_errors("task receipt"):
        receipt = run(_collect)
    if as_json:
        show(receipt)
    else:
        typer.echo(render_task_receipt(receipt))


@task_app.command("cancel")
def task_cancel(task_id: str) -> None:
    with _handle_errors("task cancel"):
        cancelled = run(ready().tasks.cancel, task_id)
    show({"cancelled": cancelled})


@task_app.command("blocked")
def task_blocked(limit: int = 100) -> None:
    """List BLOCKED/READY tasks with reason, last error, attempts and age."""
    show(run(lambda: ready().tasks.blocked_tasks(limit=limit)))


@task_app.command("continue")
def task_continue(
    task_id: str,
    reason: str = typer.Option(..., "--reason", help="why this task is resumed"),
    wait: bool = typer.Option(
        True, "--wait/--no-wait", help="block until the worker run settles (default for the one-shot CLI)"
    ),
) -> None:
    """Explicitly resume a BLOCKED/READY task with a new worker run."""
    async def _continue() -> dict:
        tasks = ready().tasks
        worker = await tasks.resolve_worker(task_id)
        if worker is None:
            raise RuntimeError(
                f"no worker registered for task {task_id}; continuation never replays implicitly"
            )
        task = await tasks.continue_task(
            task_id, actor="operator:cli", reason=reason, worker=worker, wait=wait
        )
        return task.model_dump(mode="json")

    with _handle_errors("task continue"):
        result = run(_continue)
    show(result)


@skill_app.command("list")
def skill_list() -> None:
    skills = run(lambda: ready().skills.list())
    table = Table(title="LEO Skills")
    for column in ("name", "version", "category", "status", "health"):
        table.add_column(column)
    for skill in skills:
        table.add_row(str(skill.name), skill.version, skill.category, skill.status, skill.health)
    console.print(table)


@skill_app.command("import-dir")
def skill_import_dir(
    path: str = typer.Argument(..., help="directory containing one or more SKILL.md packages"),
    replace: bool = typer.Option(
        False, "--replace", help="replace a same-named skill whose content differs"
    ),
) -> None:
    """Import SKILL.md packages, recording origin.imported_from for each."""
    from ..skills.importing import import_directory

    with _handle_errors("skill import-dir"):
        summary = run(
            import_directory, ready().skills, path,
            duplicate_action="replace" if replace else "skip",
        )
    show(summary.to_dict())


@skill_app.command("run")
def skill_run(name: str, arguments: str = "{}") -> None:
    try:
        parsed = json.loads(arguments)
    except (TypeError, ValueError) as exc:
        fail(f"invalid JSON arguments: {exc}", code=2)
    if not isinstance(parsed, dict):
        fail("skill arguments must be a JSON object", code=2)
    with _handle_errors("skill run"):
        result = run(ready().skills.run, name, parsed)
    payload = result.model_dump(mode="json") if hasattr(result, "model_dump") else result
    show({"result": payload})
    if isinstance(payload, dict) and payload.get("success") is False:
        raise typer.Exit(1)


@memory_app.command("add")
def memory_add(content: str, category: str = "semantic", kind: str = "fact") -> None:
    memory_category = _enum(category, MemoryCategory, "category")
    memory_kind = _enum(kind, MemoryKind, "kind")
    with _handle_errors("memory add"):
        record = run(ready().remember, content, category=memory_category, kind=memory_kind)
    show(record.model_dump(mode="json"))


@memory_app.command("search")
def memory_search(query: str, limit: int = 10) -> None:
    results = run(ready().search.search, query, limit=limit)
    show([m.model_dump(mode="json") for m in results])


@approval_app.command("list")
def approval_list() -> None:
    show(run(lambda: ready().permissions.pending_approvals()))


@approval_app.command("approve")
def approval_approve(approval_id: str, resolver: str = "user") -> None:
    with _handle_errors("approval approve"):
        decision = run(ready().permissions.resolve_approval, approval_id, True, resolver)
    show(decision.model_dump(mode="json"))


@approval_app.command("deny")
def approval_deny(approval_id: str, resolver: str = "user") -> None:
    with _handle_errors("approval deny"):
        decision = run(ready().permissions.resolve_approval, approval_id, False, resolver)
    show(decision.model_dump(mode="json"))


@approval_app.command("cleanup")
def approval_cleanup(
    source: str = typer.Option(None, "--source", help="only approvals requested by this actor (e.g. learning:engine)"),
    older_than: float = typer.Option(24.0, "--older-than", help="hours a pending approval must have been idle"),
    resolver: str = typer.Option("operator", "--resolver", help="who is expiring them (never a chat: actor)"),
    apply: bool = typer.Option(False, "--apply", help="actually expire them; default is a dry run"),
    limit: int = typer.Option(500, "--limit", help="maximum approvals to consider"),
) -> None:
    """Report stale pending approvals; --apply expires them (never deletes)."""
    with _handle_errors("approval cleanup"):
        report = run(
            ready().permissions.cleanup_approvals,
            source=source, older_than_hours=older_than,
            resolver=resolver, apply=apply, limit=limit,
        )
    show(report)


@grants_app.command("list")
def grants_list(
    include_expired: bool = typer.Option(False, "--all", help="include expired grants"),
) -> None:
    """List live session and workspace grants."""
    show(run(lambda: ready().permissions.list_grants(include_expired=include_expired)))


@grants_app.command("revoke")
def grants_revoke(grant_id: str) -> None:
    """Revoke one grant immediately."""
    with _handle_errors("grant revoke"):
        revoked = run(ready().permissions.revoke_grant, grant_id)
    show({"grant_id": grant_id, "revoked": revoked})


@model_app.command("presets")
def model_presets() -> None:
    """List built-in provider presets usable with `leo model add`."""
    from ..models.presets import PRESETS

    show({
        name: {
            "kind": preset["kind"],
            "base_url": preset["base_url"],
            "api_key_env": preset["api_key_env"],
            "capabilities": preset["capabilities"],
        }
        for name, preset in PRESETS.items()
    })


@model_app.command("add")
def model_add(
    name: str,
    preset: str = typer.Option("openai-compatible", "--preset", help="provider preset, see `leo model presets`"),
    model: str = typer.Option(..., "--model", help="exact model id the provider serves"),
    api_key_env: str = typer.Option(None, "--api-key-env", help="env-var NAME holding the key (never the key)"),
    base_url: str = typer.Option(None, "--base-url", help="override the preset endpoint"),
    capabilities: str = typer.Option(None, "--capabilities", help="comma-separated; e.g. text,tools,vision"),
    make_default: bool = typer.Option(False, "--default", help="also set models.default"),
    config_path: str = typer.Option("leo.yaml", "--config", help="config file to update"),
) -> None:
    """Add a model provider to the config (validated, with a backup)."""
    from ..models.presets import add_provider, build_provider_entry

    caps = [item.strip() for item in capabilities.split(",") if item.strip()] if capabilities else None
    with _handle_errors("model add"):
        entry = build_provider_entry(
            preset, model, api_key_env=api_key_env, base_url=base_url, capabilities=caps
        )
        result = add_provider(
            name, entry, config_path=config_path, make_default=make_default
        )
    show(result)


@model_app.command("chatgpt")
def model_chatgpt(action: str = typer.Argument("login", help="login, refresh or logout")) -> None:
    """Connect this LEO instance to a ChatGPT plan for all trusted channels."""
    from leo.chatgpt import PlanError, manage

    if action not in {"login", "refresh", "logout"}:
        fail("Choose login, refresh or logout.")
        return
    try:
        names = manage(_settings().paths.data, action)
    except PlanError as exc:
        fail(str(exc))
        return
    show({"models": names, "next": "Restart running LEO services. Use /model to choose the shared default."})


@model_app.command("list")
def model_list(
    all_models: bool = typer.Option(
        False, "--all", help="fetch each provider's live model catalog"
    ),
    provider: str | None = typer.Option(None, "--provider", help="only this configured slot"),
    refresh: bool = typer.Option(
        False, "--refresh", help="always fetch live catalogs (the default for --all)"
    ),
) -> None:
    """List configured slots, or --all for the providers' live catalogs."""
    slots = _settings().models.providers
    if provider and provider not in slots:
        fail(f"unknown provider slot: {provider}")
        return
    if not all_models:
        show({
            name: item.model_dump(mode="json")
            for name, item in slots.items() if provider in (None, name)
        })
        return

    from ..models.catalog import fetch_catalog

    details: dict[str, Any] = {}
    errors: list[dict[str, str]] = []
    every_model: list[str] = []
    plan_models: list[str] | None = None
    plan_error = ""
    for name, item in slots.items():
        if provider and name != provider:
            continue
        if item.kind == "chatgpt":
            from leo.chatgpt import PREFIX, PlanError, manage

            if plan_models is None:
                try:
                    plan_models = [slot[len(PREFIX):] for slot in manage(_settings().paths.data, "refresh")]
                except PlanError as exc:
                    plan_error = str(exc)
                    plan_models = []
                    errors.append({"provider": "chatgpt", "detail": plan_error})
            details["chatgpt"] = {"source": "unavailable" if plan_error else "live",
                                  "models": plan_models, "detail": plan_error}
            every_model.extend(value for value in plan_models if value not in every_model)
            continue
        if item.kind == "mock" or not item.base_url:
            details[name] = {
                "source": "configured",
                "models": [item.model] if item.model else [],
                "detail": "no live catalog endpoint",
            }
            continue
        key = os.getenv(item.api_key_env) if item.api_key_env else None
        catalog = fetch_catalog(
            item.base_url, api_key=key, kind=item.kind,
            timeout=float(item.timeout_seconds or 8.0),
            extra_headers=dict(item.extra_headers or {}),
            sleep=_catalog_retry_pause,
        )
        if catalog.ok and catalog.models:
            models = list(catalog.models)
            source = "live"
        else:
            models = []
            source = "unavailable"
            errors.append({"provider": name, "detail": catalog.detail})
        details[name] = {"source": source, "models": models, "detail": catalog.detail}
        for value in models:
            if value not in every_model:
                every_model.append(value)
    live = [name for name, item in details.items() if item["source"] == "live"]
    show({
        "all": True,
        # True only when at least one live catalog was read and no provider
        # failed; each provider's `source` stays the per-slot truth.
        "refreshed": bool(live) and not errors,
        "providers": details,
        "models": every_model,
        "errors": errors,
    })


@model_app.command("status")
def model_status() -> None:
    """Report live-vs-simulated model state explicitly."""
    show(_settings().model_status())


@model_app.command("usage")
def model_usage() -> None:
    show(run(lambda: ready().router.usage_report()))


@model_app.command("breakdown")
def model_breakdown(
    conversation: str = typer.Option("", "--conversation", help="only this conversation id"),
    since: str = typer.Option("", "--since", help="only rows at or after this ISO timestamp"),
    limit: int = typer.Option(20, "--limit", min=1, max=500, help="per-turn rows to print"),
    aggregate: bool = typer.Option(True, "--aggregate/--no-aggregate", help="print mean/p95 per part"),
) -> None:
    """Per-turn input-token breakdown by part (characters/4 ESTIMATE).

    Every number is a local estimate of the assembled prompt, never the
    provider's tokenizer count. Provider-reported usage stays in
    `leo model usage`.
    """
    from ..models.breakdown import TOKEN_METHOD

    async def _collect() -> dict[str, Any]:
        app = ready()
        store = getattr(app, "breakdown_store", None)
        if store is None:
            return {"estimated": True, "method": TOKEN_METHOD, "turns": [], "aggregate": {}}
        rows = await store.rows(
            conversation_id=conversation or None, since=since or None, limit=limit
        )
        payload: dict[str, Any] = {
            "estimated": True,
            "method": TOKEN_METHOD,
            "turns": [row.as_dict() for row in rows],
        }
        if aggregate:
            payload["aggregate"] = await store.aggregate(
                conversation_id=conversation or None, since=since or None
            )
        return payload

    show(run(_collect))


@agent_app.command("list")
def agent_list() -> None:
    show([a.model_dump(mode="json") for a in run(lambda: ready().agent_registry.list())])


@service_app.command("status")
def service_status_command() -> None:
    """Report the installed service's state, pid, uptime and version."""
    from ..service_control import status

    show(status().as_dict())


@service_app.command("logs")
def service_logs_command(
    lines: int = typer.Argument(100, help="how many lines to tail (bounded)"),
) -> None:
    """Tail the service log (journalctl on Linux, LaunchAgent files on macOS)."""
    from ..service_control import logs

    result = logs(lines)
    for line in result.get("lines") or []:
        typer.echo(line)
    if result.get("error"):
        typer.echo(f"({result['error']})", err=True)


@service_app.command("restart")
def service_restart_command(
    yes: bool = typer.Option(False, "--yes", "-y", help="skip the confirmation"),
) -> None:
    """Gracefully restart the LEO service (stop, bounded wait, start)."""
    from ..service_control import restart, status

    if not yes:
        current = status()
        typer.confirm(
            f"Restart {current.name or 'the LEO service'}? "
            f"(currently {'running, pid ' + str(current.pid) if current.running else 'not running'})",
            abort=True,
        )
    report = restart()
    show(report)
    if not report.get("restarted"):
        raise typer.Exit(1)


@whatsapp_app.command("link")
def whatsapp_link(
    owner: str = typer.Option("owner", "--owner", help="local owner id recorded for this session"),
    timeout: float = typer.Option(600.0, "--timeout", help="seconds to wait for the QR scan"),
    stay: bool = typer.Option(False, "--stay", help="keep the linked session open until Ctrl+C"),
    no_browser: bool = typer.Option(False, "--no-browser", help="print the local page URL instead of opening it"),
) -> None:
    """Link this computer as a WhatsApp device by scanning a QR code.

    Uses the unofficial WhatsApp Web protocol (Baileys), not the Meta Cloud
    API. This links your personal account and carries WhatsApp ToS and
    account-ban risk; continue only if you accept that for this account.
    Credentials stay in .leo/whatsapp/ and are never printed.
    """
    from ..integrations.whatsapp_link import LinkUnavailable, run_device_link, state_message

    def notify(kind: str, data: Any) -> None:
        if kind == "page":
            console.print(f"Link page: [cyan]{data}[/cyan]")
            console.print("Scan the code shown there with WhatsApp → Linked devices → Link a device.")
        elif kind == "state" and isinstance(data, dict):
            state = str(data.get("state") or "")
            if state == "connected":
                user = data.get("user") or {}
                who = user.get("name") or user.get("id") or "this account"
                console.print(f"[green]Connected[/green] as {who}. Credentials saved.")
            elif state in {"logged_out", "error", "cancelled"}:
                detail = data.get("error")
                console.print(f"[yellow]{state_message(state)}[/yellow]" + (f" ({detail})" if detail else ""))
            else:
                console.print(state_message(state))
        elif kind == "error":
            console.print(f"[red]Bridge failed:[/red] {type(data).__name__}: {data}")

    try:
        result = run(
            run_device_link,
            owner,
            timeout=timeout,
            stay=stay,
            open_page=not no_browser,
            notify=notify,
        )
    except LinkUnavailable as exc:
        fail(str(exc), code=2)
        return
    except ValueError as exc:
        fail(str(exc), code=2)
        return
    show(result.as_dict())
    if result.as_dict()["state"] != "connected":
        raise typer.Exit(1)


@whatsapp_app.command("status")
def whatsapp_status(
    owner: str = typer.Option("owner", "--owner", help="local owner id recorded for this session"),
) -> None:
    """Show bridge readiness and whether saved device credentials exist."""
    from ..integrations.whatsapp_link import bridge_status

    show(bridge_status(owner))


@whatsapp_app.command("logout")
def whatsapp_logout(
    owner: str = typer.Option("owner", "--owner", help="local owner id recorded for this session"),
    yes: bool = typer.Option(False, "--yes", help="do not prompt for confirmation"),
) -> None:
    """Unlink this computer and delete the saved WhatsApp credentials."""
    from ..integrations.whatsapp_link import LinkUnavailable, ensure_ready
    from ..integrations.whatsapp_bridge import BridgeConfig, BridgeError, WhatsAppBridgeManager

    if not yes:
        typer.confirm(
            "Unlink this computer from WhatsApp and delete saved credentials?",
            abort=True,
        )

    async def forget() -> dict[str, Any]:
        ensure_ready()
        manager = WhatsAppBridgeManager(BridgeConfig(owner_id=owner, actor="default", enabled=True))
        auth = manager.session_auth
        async with manager:
            await manager.start(owner_id=owner, auth=auth)
            return await manager.repair(owner_id=owner, forget=True, auth=auth)

    try:
        result = run(forget)
    except LinkUnavailable as exc:
        fail(str(exc), code=2)
        return
    except (ValueError, PermissionError) as exc:
        fail(f"whatsapp logout: {exc}", code=2)
        return
    except BridgeError as exc:
        fail(f"whatsapp logout: {exc}")
        return
    show({"unlinked": True, "state": result.get("state"), "linked": bool(result.get("linked"))})


@whatsapp_app.command("serve")
def whatsapp_serve(
    owner: str = typer.Option("owner", "--owner", help="local owner id recorded for this session"),
    allow: list[str] = typer.Option(None, "--allow", help="phone number allowed to chat (repeatable, with country code)"),
    allow_all: bool = typer.Option(False, "--allow-all", help="answer ANY sender — explicit, risky opt-in"),
    groups: bool = typer.Option(False, "--groups", help="also answer group chats (sender must still be allowed)"),
    debug: bool = typer.Option(False, "--debug", help="print sanitized bridge diagnostics (never message text)"),
) -> None:
    """Answer WhatsApp messages with LEO until Ctrl+C.

    Requires a linked session (`leo whatsapp link`). Inbound text is treated as
    untrusted content; high-risk tool calls still require approval. Without
    --allow or --allow-all this refuses to answer anyone.
    """
    from ..integrations.whatsapp_msg import run_message_agent
    from ..integrations.whatsapp_bridge import BridgeError
    from ..integrations.whatsapp_link import LinkUnavailable

    def notify(kind: str, data: Any) -> None:
        if kind == "warning" and isinstance(data, dict):
            names = ", ".join(str(name) for name in (data.get("missing") or []))
            console.print(
                f"[yellow]Model environment incomplete:[/yellow] {names} is unset. "
                "Replies will fail until the same provider variables as `leo chat` are exported."
            )
        elif kind == "status" and isinstance(data, dict):
            user = data.get("user") or {}
            who = user.get("name") or user.get("id") or "this account"
            console.print(f"[green]Connected[/green] as {who}. Listening for messages…")
            if allow_all:
                console.print("[yellow]--allow-all: ANY WhatsApp sender can talk to LEO.[/yellow]")
            else:
                console.print("Allowed numbers: " + ", ".join(allow or []))
        elif kind == "message" and isinstance(data, dict):
            console.print(f"Message from {data.get('sender')} ({data.get('chars')} chars) — answering…")
        elif kind == "replied" and isinstance(data, dict):
            console.print(f"[green]Replied[/green] to {data.get('sender')} ({data.get('chars')} chars).")
        elif kind == "ignored" and isinstance(data, dict):
            console.print(f"Ignored message from {data.get('sender')} (not allowed).")
        elif kind == "failed" and isinstance(data, dict):
            console.print(f"[yellow]Turn failed[/yellow] for {data.get('sender')}: {data.get('error')}")
        elif kind == "diagnostic":
            console.print(f"[dim][diag] {data}[/dim]")

    try:
        result = run(
            run_message_agent,
            owner,
            allow=list(allow or []),
            allow_all=allow_all,
            include_groups=groups,
            debug=debug,
            notify=notify,
        )
    except LinkUnavailable as exc:
        fail(str(exc), code=2)
        return
    except BridgeError as exc:
        fail(f"whatsapp serve: {exc}", code=2)
        return
    except KeyboardInterrupt:
        console.print("\nStopped.")
        return
    show(result.as_dict())
    if result.as_dict()["state"] != "connected":
        raise typer.Exit(1)


_MAINTENANCE_TABLES = (
    "events", "event_deliveries", "event_outbox", "tasks", "agent_runs",
    "messages", "model_usage",
)


@maintenance_app.command("restore-snapshot")
def maintenance_restore_snapshot(source: str, destination: str) -> None:
    """Verify a .db or .db.gz into a NEW file. Never switch the running database."""
    import sqlite3
    import zlib
    from pathlib import Path
    from ..update.snapshot import restore_snapshot

    try:
        restore_snapshot(Path(source), Path(destination))
    except (ValueError, OSError, sqlite3.Error, EOFError, zlib.error) as exc:
        fail(f"snapshot restore failed: {exc}")
        return
    show({"verified": True, "destination": destination})


def _maintenance_settings() -> Settings:
    """Resolve the existing deployment database without starting LEO or migrating it."""
    from pathlib import Path
    from .. import db

    settings = Settings.load()
    if not db.database_path_configured():
        path = Path(os.getenv("LEO_DB_PATH") or settings.db_path).expanduser().resolve()
        if not path.is_file():
            raise ValueError(f"No initialized LEO database at {path}")
        db.set_db_path(path)
    return settings


@maintenance_app.command("payloads")
def maintenance_payloads() -> None:
    """Scan operational columns and event topics without printing raw content."""
    from .. import db

    async def collect():
        report = {}
        for table, fields in (
            ("tasks", ("result", "metadata", "history", "evidence", "checkpoints")),
            ("agent_runs", ("result", "metadata", "evaluations")),
        ):
            columns = ", ".join(
                f"COALESCE(SUM(length(CAST({field} AS BLOB))),0) AS {field}" for field in fields
            )
            report[table] = dict(await db.fetchone(f"SELECT {columns} FROM {table}"))
        report["largest_event_topics"] = [dict(row) for row in await db.fetchall(
            "SELECT topic, COUNT(*) AS rows, SUM(length(CAST(payload AS BLOB))) AS bytes, "
            "MAX(length(CAST(payload AS BLOB))) AS largest_bytes FROM events "
            "GROUP BY topic ORDER BY bytes DESC LIMIT 15"
        )]
        return report

    with _handle_errors("maintenance payloads"):
        _maintenance_settings()
        show(run(collect))


@maintenance_app.command("status")
def maintenance_status() -> None:
    """Report retention windows, database size and table sizes (read-only)."""
    from .. import db
    from ..maintenance import budget_status, storage_stats

    async def _collect() -> dict[str, Any]:
        settings = _maintenance_settings()
        cfg = settings.storage
        sizes: dict[str, int] = {}
        from pathlib import Path
        from ..update.snapshot import snapshot_status
        home = Path(os.getenv("LEO_HOME") or Path.home() / ".config" / "leo")
        for table in _MAINTENANCE_TABLES:
            try:
                row = await db.fetchone(f"SELECT COUNT(*) AS n FROM {table}")  # noqa: S608 - fixed names
            except Exception:  # noqa: BLE001 - a missing table is simply zero
                row = None
            sizes[table] = int(row["n"] or 0) if row is not None else 0
        stats = await storage_stats(max_age=0)
        stats.update(budget_status(stats, cfg))
        return {
            "policy": {
                "event_days": cfg.event_days,
                "delivery_days": cfg.delivery_days,
                "failed_delivery_days": getattr(cfg, "failed_delivery_days", 30),
                "task_days": cfg.task_days,
                "large_output_hours": cfg.large_output_hours,
                "retention_batch_size": getattr(cfg, "retention_batch_size", 50),
                "task_retention_days": getattr(cfg, "task_retention_days", 0),
                "agent_run_days": getattr(cfg, "agent_run_days", 0),
                "message_days": getattr(cfg, "message_days", 0),
                "message_keep_recent": getattr(cfg, "message_keep_recent", 200),
                "task_payload_chars": cfg.task_payload_chars,
                "tool_content_days": cfg.tool_content_days,
                "tool_content_chars": cfg.tool_content_chars,
                "tool_keep_recent_turns": cfg.tool_keep_recent_turns,
                "usage_days": cfg.usage_days,
                "vacuum_enabled": getattr(cfg, "vacuum_enabled", False),
                "scheduled": bool(cfg.retention_enabled),
                "cron": cfg.retention_cron,
                "timezone": getattr(cfg, "retention_timezone", "Asia/Karachi"),
            },
            "rows": sizes,
            "snapshots": snapshot_status(home, cfg),
            "total_rows": sum(sizes.values()),
            "storage": stats,
        }

    with _handle_errors("maintenance status"):
        show(run(_collect))


@maintenance_app.command("retention")
def maintenance_retention(
    dry_run: bool = typer.Option(
        False, "--dry-run", help="Count what would change without deleting anything."
    ),
) -> None:
    """Run the retention pass now and print the per-table counts."""
    from ..maintenance import run_retention

    with _handle_errors("maintenance retention"):
        if dry_run:
            report = run(run_retention, _maintenance_settings(), dry_run=True)
        else:
            report = run(run_retention, _maintenance_settings())
    show(report.as_dict())


@cli.command("events")
def events(topic: str | None = None, limit: int = 20) -> None:
    show([e.model_dump(mode="json") for e in run(lambda: ready().events.history(topic, limit))])


@cli.command("metrics")
def metrics() -> None:
    show(run(ready().metrics))


@cli.command("integrations")
def integrations(sync: bool = typer.Option(False, "--sync", help="upsert channel records into the local database")) -> None:
    """List every channel adapter with its honest status, or sync them to the DB."""
    if sync:
        ready()  # initializes the database the records are synced into
        from ..integrations.channels import sync_integration_records

        show(run(sync_integration_records))
        return
    from ..integrations.channels import integration_records

    show([record.model_dump(mode="json") for record in integration_records()])


@cli.command("backup")
def backup(
    list_only: bool = typer.Option(False, "--list", help="list existing backups, newest first"),
    keep: int = typer.Option(7, "--keep", min=1, help="how many backups to retain"),
) -> None:
    """Snapshot the database to <db_dir>/backups/<utc>.db (safe while LEO runs)."""
    from ..core.backup import BackupError, backup_dir, create_backup, list_backups

    if list_only:
        rows = list_backups(_db_path_for_backup())
        if not rows:
            typer.echo(f"no backups in {backup_dir(_db_path_for_backup())}")
            return
        show(rows)
        return
    try:
        result = create_backup(_db_path_for_backup(), keep=keep)
    except BackupError as exc:
        fail(str(exc), code=1)
        return
    typer.echo(f"backup written: {result['path']}")
    typer.echo(
        f"integrity: {result['integrity']} | {result['bytes']} bytes | "
        f"{result['kept']} retained"
    )
    if result["pruned"]:
        typer.echo(f"pruned: {', '.join(result['pruned'])}")


@cli.command("restore")
def restore(
    backup_file: str = typer.Argument(..., help="path to a <utc>.db backup file"),
    force: bool = typer.Option(False, "--force", help="overwrite an existing database / ignore WAL sidecars"),
) -> None:
    """Replace the live database with a backup. Stop LEO first."""
    from ..core.backup import BackupError, restore_backup

    try:
        result = restore_backup(_db_path_for_backup(), backup_file, force=force)
    except BackupError as exc:
        fail(str(exc), code=1)
        return
    typer.echo(f"restored from: {result['restored_from']}")
    typer.echo(f"integrity: {result['integrity']}")
    counts = result.get("counts", {})
    if counts:
        typer.echo("rows: " + ", ".join(f"{name}={count}" for name, count in sorted(counts.items())))
    if result["forced"]:
        typer.echo("(forced: existing database was overwritten)")


def _db_path_for_backup() -> "Path":
    """The database path without initializing it — restore must not create one.

    ``Settings()`` ignores ``LEO_CONFIG`` and YAML/env path overrides, so it
    answered ``<cwd>/.leo/data/leo.db`` even with ``paths.data`` configured —
    backing up the wrong database while reporting success. ``Settings.load()``
    is what the app and ``leo doctor`` resolve, so it is what backup/restore
    must resolve too. The db-module fast path stays for a live session that
    already pinned the path.
    """
    from .. import db as db_module

    if db_module.database_path_configured():
        return db_module.get_db_path()
    from ..config import Settings

    return Settings.load().db_path


def _run_security_probes(settings: Any, *, as_json: bool) -> None:
    """Run the exposure probes and exit non-zero on any fail."""
    from ..security.probes import run_security_probes, worst_status

    results = run_security_probes(settings, settings.db_path)
    if as_json:
        show([
            {"name": r.name, "status": r.status, "detail": r.detail}
            for r in results
        ])
    else:
        for r in results:
            typer.echo(f"{r.status.upper()} {r.name}: {r.detail}")
        worst = worst_status(results)
        typer.echo(
            f"{sum(1 for r in results if r.status == 'pass')}/{len(results)} "
            f"probes passed (worst: {worst})"
        )
    if worst_status(results) in ("fail", "error"):
        raise typer.Exit(1)


def _should_open_tui() -> bool:
    """Bare ``leo`` opens the chat only for an interactive terminal."""
    import sys

    try:
        return bool(sys.stdin.isatty() and sys.stdout.isatty())
    except (AttributeError, ValueError):
        return False


@cli.callback(invoke_without_command=True)
def _root(
    ctx: typer.Context,
    tui: bool = typer.Option(
        False, "--tui", help="Launch the full-screen TUI (falls back to the rich REPL)"),
) -> None:
    """Bare invocation: open the terminal chat, or print help when piped."""
    if ctx.invoked_subcommand not in ("onboard", "doctor", "configure"):
        from ..onboarding_wizard import apply_env_file

        apply_env_file()
    if ctx.invoked_subcommand is not None:
        return
    if tui:
        _start_chat(None, ink=True)
    if _should_open_tui():
        _start_chat(None)
    typer.echo(ctx.get_help())
    raise typer.Exit(0)


@computer_app.command("run")
def computer_run(
    task: str = typer.Argument(..., help="what to do on the desktop"),
    live: bool = typer.Option(
        True, "--live/--dry-run",
        help="act on the computer (default) or only plan and record",
    ),
    decider: str = typer.Option("model", "--decider", help="model | local"),
    max_turns: int = typer.Option(24, "--max-turns", min=1, max=200),
    read_screen: bool = typer.Option(True, "--read-screen/--no-read-screen", help="read the screen with the vision model when the client has no accessibility table"),
) -> None:
    """Run one desktop task (acts by default; --dry-run plans and records only)."""
    from ..computer.cli import DECIDERS, _run

    decider = decider.strip().lower()
    if decider not in DECIDERS:
        raise typer.BadParameter(f"unknown decider {decider!r}; use model or local")
    app = ready()
    result = run(
        _run, app, task, live=live, decider_spec=decider,
        max_turns=max_turns, read_screen=read_screen,
    )
    typer.echo(f"{result.status}: {result.summary or '(no summary)'}")
    raise typer.Exit(code=0 if result.status == "done" else 1)


def main() -> None:
    cli()


if __name__ == "__main__":
    main()
