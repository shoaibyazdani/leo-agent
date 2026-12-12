"""Private device cards travel directly through the adapter, outside model history."""
from __future__ import annotations

import asyncio
import os
import re
import secrets
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlsplit

from filelock import FileLock, Timeout

from ..chatgpt import PlanError
from ..codex_device import ERROR, PREFIX, home, save_catalog, server
from .callbacks import approval_senders

HELP = "🐶 ChatGPT via Codex\n/chatgpt login · /chatgpt status · /chatgpt models\n/chatgpt usage · /chatgpt cancel · /chatgpt logout"
LOCKED = "🔒 Use a verified owner’s private chat to manage ChatGPT."
CANCELLED = "❌ ChatGPT sign-in cancelled."
MENU = [[{"text": "🤖 Select Model", "callback_data": "gpt:models"},
         {"text": "📊 Check Usage", "callback_data": "gpt:usage"}],
        [{"text": "🔌 Disconnect", "callback_data": "gpt:logout"}]]


def owner(settings, channel, sender, target, private=False):
    if not sender or not target:
        return False
    policy = settings.channels.policies.get(channel)
    if policy and policy.mode != "allowlist":
        return False
    allowed = approval_senders(settings, channel)
    if sender not in allowed or "*" in allowed:
        return False
    chosen = os.getenv(f"LEO_{channel.upper()}_OWNER_ID") or (allowed[0] if len(allowed) == 1 else "")
    if sender != chosen:
        return False
    if channel == "telegram":
        return sender.isdecimal() and target == sender
    if channel == "whatsapp":
        return sender == target and sender.isdecimal()
    if channel == "slack":
        return private and target.startswith("D")
    if channel == "discord" and private and sender.isdecimal() and target.isdecimal():
        from ..integrations.secrets import credential

        # A fixed webhook would redirect a private prompt to its own room.
        return not credential("DISCORD_WEBHOOK_URL")
    return False


@dataclass
class Attempt:
    identity: tuple[str, str]
    nonce: str = field(default_factory=lambda: secrets.token_hex(8))
    task: asyncio.Task | None = None


_pending: dict[Any, Attempt] = {}


def buttons(models):
    return [[{"text": "⭐ Set default · " + label, "callback_data": "mdl:" + PREFIX + slug}]
            for slug, label in models.items()]


def listing(models):
    if not models:
        return "🐶 No eligible Codex models found."
    return "🐶 Choose the shared default for all channels and tasks\n" + "\n".join(
        "/model " + PREFIX + slug for slug in models
    )


@asynccontextmanager
async def _account_session(data, timeout=30):
    # Gateway and terminal may both be active on the same host.
    root = home(data)
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    try:
        with FileLock(root / "leo-account.lock", timeout=0):
            async with server(data, timeout=timeout) as client:
                yield client
    except Timeout:
        raise PlanError("⏳ Another process is managing this connection. Try again shortly.") from None


async def ensure_device_model(data, slug):
    """Repair a missing catalog only from this worker's own signed-in Codex."""
    from ..codex_device import catalog

    if slug in catalog(data):
        return True
    if not (home(data) / "auth.json").is_file():
        return False
    try:
        async with _account_session(data) as client:
            account = (await client.rpc("account/read", refreshToken=False)).get("account") or {}
            return account.get("type") == "chatgpt" and slug in await client.models(data)
    except (PlanError, OSError, ValueError, KeyError):
        return False


async def _login(data, send, erase, attempt):
    message_id = None
    try:
        async with _account_session(data, timeout=960) as client:
            current = (await client.rpc("account/read")).get("account")
            if current:
                await send("✅ Already connected. Use /chatgpt models or disconnect first.", MENU)
                return
            prompt = await client.rpc("account/login/start", type="chatgptDeviceCode")
            url, code, login_id = prompt["verificationUrl"], prompt["userCode"], prompt["loginId"]
            parsed = urlsplit(url)
            if (parsed.scheme != "https" or parsed.netloc not in {"auth.openai.com", "chatgpt.com"}
                    or not re.fullmatch(r"[A-Za-z0-9-]{4,32}", code) or not login_id):
                raise PlanError(ERROR)
            telegram = attempt.identity[0] == "telegram"
            if telegram:
                # Only the validated code belongs in the copyable inline span.
                code = f"`{code}`"
            display_url = re.sub(r"([_*`\[])", r"\\\1", url) if telegram else url
            try:
                message_id = await send(
                    f"🐶 Connect your ChatGPT account\n\n🔑 {code}\n🔗 {display_url}\n\n"
                    "Enter this code only on OpenAI’s site. Never forward it. "
                    "Selecting a model shares plan usage across this LEO instance.\n"
                    "⏳ Waiting for authorization…\n/chatgpt cancel",
                    [[{"text": "🔗 Continue with ChatGPT", "url": url}],
                     [{"text": "❌ Cancel", "callback_data": "gpt:cancel:" + attempt.nonce}]],
                    **({"markdown": True} if telegram else {}),
                )
                async with asyncio.timeout(900):
                    while True:
                        method, event = await client.event()
                        if method == "account/login/completed" and event.get("loginId") == login_id:
                            if not event.get("success"):
                                raise PlanError("⌛ Sign-in expired or declined. Retry /chatgpt login.")
                            break
            except (Exception, asyncio.CancelledError):
                with suppress(Exception):
                    await asyncio.wait_for(client.rpc("account/login/cancel", loginId=login_id), 3)
                raise
            finally:
                if message_id:
                    with suppress(Exception):
                        await erase(message_id)
            account = (await client.rpc("account/read")).get("account") or {}
            if account.get("type") != "chatgpt":
                raise PlanError(ERROR)
            await client.models(data)
            await send("🐶 ChatGPT connected successfully ✅\nChoose a model to start using your plan.\n/chatgpt models", MENU)
    except asyncio.CancelledError:
        raise
    except PlanError as exc:
        with suppress(Exception):
            await send(str(exc) + "\nCheck that device-code login is enabled in ChatGPT security settings.")
    except Exception:
        with suppress(Exception):
            await send(ERROR)
    finally:
        _pending.pop(data, None)


async def command(data, action, identity, send, erase):
    current = _pending.get(data)
    if action.startswith("cancel:") and (not current or action != "cancel:" + current.nonce):
        return await send("⌛ That sign-in is no longer active.")
    if action == "cancel" or action.startswith("cancel:"):
        if not current or current.identity != identity:
            return await send("🐶 No pending sign-in in this chat.")
        current.task.cancel()
        with suppress(asyncio.CancelledError):
            await current.task
        _pending.pop(data, None)
        return await send(CANCELLED)
    if current:
        return await send("⏳ Sign-in pending. Use /chatgpt cancel in the original chat to stop it.")
    if action == "login":
        attempt = _pending[data] = Attempt(identity)
        attempt.task = asyncio.create_task(_login(data, send, erase, attempt))
        return
    if action not in {"logout", "status", "usage", "models"}:
        return await send(HELP)
    try:
        async with _account_session(data) as client:
            if action == "logout":
                await client.rpc("account/logout")
                save_catalog(data, {})
                return await send("🔌 Codex disconnected. Use /model to choose another provider.")
            account = (await client.rpc("account/read", refreshToken=False)).get("account") or {}
            if account.get("type") != "chatgpt":
                save_catalog(data, {})
                return await send("🔒 Codex disconnected. Start with /chatgpt login.")
            if action == "usage":
                limits = (await client.rpc("account/rateLimits/read")).get("rateLimits") or {}
                lines = []
                for key in ("primary", "secondary"):
                    window = limits.get(key) or {}
                    if "usedPercent" in window:
                        label = f"{window['windowDurationMins']} min" if window.get("windowDurationMins") else key
                        lines.append(f"{label} · {window['usedPercent']}% used")
                return await send("📊 Codex usage\n" + ("\n".join(lines) or "No limits reported."))
            if action == "models":
                models = await client.models(data)
                return await send(listing(models), buttons(models))
            return await send("🐶 ChatGPT connected via Codex ✅\n/chatgpt models · /chatgpt usage", MENU)
    except PlanError as exc:
        return await send(str(exc))


async def handle(settings, adapter, channel, sender, target, text, *, private=False):
    matched = re.fullmatch(r"/chatgpt(?:@\w+)?(?:\s+(.*))?", text.strip(), re.I)
    if not matched:
        return False
    if not owner(settings, channel, sender, target, private):
        if sender and sender in approval_senders(settings, channel):
            await adapter.send(target, LOCKED)
        return True

    async def send(message, rows=None, *, markdown=False):
        options = {}
        if channel == "telegram":
            options["plain_text"] = not markdown
            if rows:
                options["reply_markup"] = {"inline_keyboard": rows}
        result = await adapter.send(target, message, **options)
        if isinstance(result, dict):
            if result.get("success") is False:
                raise PlanError(ERROR)
            return result.get("message_id")

    async def erase(message_id):
        with suppress(Exception):
            if await adapter.delete_message(target, message_id):
                return
        if hasattr(adapter, "edit_message_text"):
            await adapter.edit_message_text(target, message_id, "🔒 Code closed.", {"inline_keyboard": []})

    # This path bypasses the normal worker and its typing loop.
    if channel == "telegram" and callable(getattr(adapter, "send_typing", None)):
        with suppress(Exception):
            await asyncio.wait_for(adapter.send_typing(target), timeout=1)
    await command(settings.paths.data.resolve(), (matched[1] or "status").lower(), (channel, sender), send, erase)
    return True
