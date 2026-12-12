"""Codex-managed sign-in. Only Codex reads or writes its OAuth credentials."""
from __future__ import annotations

import asyncio
import json
import os
import re
import tempfile
from contextlib import asynccontextmanager, suppress
from pathlib import Path
from typing import Any

from .chatgpt import PlanError, _directory

PREFIX = "leo-codex-"
ERROR = "⚠️ Codex could not complete the request. Check /chatgpt status and try again."


def home(data: Path) -> Path:
    return _directory(data) / "codex"


def catalog(data: Path) -> dict[str, str]:
    try:
        return json.loads((home(data) / "leo-models.json").read_text(encoding="utf8"))
    except (OSError, ValueError):
        return {}


def save_catalog(data: Path, models: dict[str, str]) -> None:
    with tempfile.NamedTemporaryFile(dir=home(data), mode="w", delete=False) as tmp:
        json.dump(models, tmp)
    os.replace(tmp.name, home(data) / "leo-models.json")


class Server:
    """One stdio session per operation. Queue notifications racing an RPC reply."""

    def __init__(self, process: asyncio.subprocess.Process):
        self.process = process
        self.serial = 0
        self.pending: list[dict] = []

    async def send(self, packet: dict) -> None:
        stream = self.process.stdin
        stream.write(json.dumps(packet).encode() + b"\n")
        await stream.drain()

    async def read(self) -> dict:
        while True:
            line = await self.process.stdout.readline()
            if not line:
                raise PlanError(ERROR)
            packet = json.loads(line)
            if "method" in packet and "id" in packet:
                # Never grant Codex-side tools, credentials, or approvals.
                await self.send({"id": packet["id"], "error": {"code": -32601, "message": "Unavailable"}})
                continue
            return packet

    async def rpc(self, method: str, **params: Any) -> dict:
        self.serial += 1
        await self.send({"id": self.serial, "method": method, "params": params})
        while True:
            packet = await self.read()
            if packet.get("id") == self.serial:
                if "error" in packet:
                    raise PlanError(ERROR)
                return packet.get("result") or {}
            if "method" in packet:
                self.pending.append(packet)

    async def event(self) -> tuple[str, dict]:
        packet = self.pending.pop(0) if self.pending else await self.read()
        return packet.get("method", ""), packet.get("params") or {}

    async def models(self, data: Path) -> dict[str, str]:
        models = {}
        cursor = None
        while True:
            page = await self.rpc("model/list", cursor=cursor, includeHidden=False)
            for row in page["data"]:
                slug = row["model"]
                if not row.get("hidden") and re.fullmatch(r"[a-z0-9][a-z0-9._-]{0,47}", slug):
                    models[slug] = row.get("displayName") or slug
            cursor = page.get("nextCursor")
            if not cursor:
                break
        save_catalog(data, models)
        return models


@asynccontextmanager
async def server(data: Path, timeout: float = 30):
    root = home(data)
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    env = {k: v for k, v in os.environ.items() if k in {
        "PATH", "SystemRoot", "SYSTEMROOT", "TEMP", "TMP", "LANG", "SSL_CERT_FILE",
    }}
    env.update(CODEX_HOME=str(root), HOME=str(root), USERPROFILE=str(root))
    try:
        from codex_cli_bin import bundled_codex_path

        with tempfile.TemporaryDirectory() as work:
            child = await asyncio.create_subprocess_exec(
                str(bundled_codex_path()), "app-server", "--listen", "stdio://",
                "-c", 'cli_auth_credentials_store="file"', "-c", "features.shell_tool=false",
                "-c", "features.multi_agent=false", "-c", 'web_search="disabled"',
                "-c", "features.apps=false", "-c", "features.plugins=false",
                env=env, cwd=work, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL, limit=16 * 1024 * 1024,
            )
            try:
                async with asyncio.timeout(timeout):
                    client = Server(child)
                    await client.rpc("initialize", clientInfo={"name": "leo_agent", "version": "1.0"},
                                     capabilities={"experimentalApi": True})
                    await client.send({"method": "initialized"})
                    yield client
            finally:
                child.stdin.close()
                try:
                    await asyncio.wait_for(child.wait(), 2)
                except TimeoutError:
                    with suppress(ProcessLookupError):
                        child.kill()
                    await child.wait()
    except ImportError:
        raise PlanError("⚠️ This installation lacks the Codex runtime. Update LEO on a supported host.") from None
    except (OSError, ValueError, KeyError, TypeError, TimeoutError):
        raise PlanError(ERROR) from None
