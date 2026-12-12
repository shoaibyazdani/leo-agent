"""One local ChatGPT plan connection per LEO data directory.

Only the host handles OAuth. Neither credentials nor login URLs go through
LEO's chat history, configuration, API or channel transports.
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import secrets
import tempfile
import time
import uuid
import webbrowser
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlencode, urlsplit

import httpx
import jwt
from filelock import FileLock, Timeout

AUTH = "https://auth.openai.com"
RESOURCE = "https://api.openai.com/v1"
TOKEN = AUTH + "/api/accounts/oauth/token"
DIRECT = "chatgpt.tokens.use.direct"
DYNAMIC = "dynamic_agent_client"
PREFIX = "chatgpt-"
Record = dict[str, Any]


class PlanError(RuntimeError):
    """A user-facing message safe for channel delivery."""


def _directory(data: Path) -> Path:
    key = hashlib.sha256(os.fsencode(data.resolve())).hexdigest()[:24]
    return Path.home() / ".config" / "leo" / "chatgpt" / key


def _read(root: Path) -> Record:
    try:
        record = json.loads((root / "session.json").read_text(encoding="utf8"))
        if not isinstance(record, dict):
            raise ValueError
        return record
    except FileNotFoundError:
        return {}
    except (ValueError, OSError):
        raise PlanError("Cannot read the local ChatGPT connection.") from None


def _save(root: Path, record: Record) -> None:
    with tempfile.NamedTemporaryFile(dir=root, mode="w", delete=False) as tmp:
        json.dump(record, tmp)
    try:
        os.replace(tmp.name, root / "session.json")
    finally:
        Path(tmp.name).unlink(missing_ok=True)


def slots(data: Path, default: str) -> Record:
    from leo.config import ModelProviderConfig

    try:
        record = _read(_directory(data))
        models = record.get("models", {}) if DIRECT in record.get("scope", "").split() else {}
    except PlanError:
        models = {}
    # Keep a disconnected default reserved so config repair cannot silently
    # move traffic onto a metered API key after logout or a restart.
    if default.startswith(PREFIX) and default[len(PREFIX):] not in models:
        models[default[len(PREFIX):]] = "Disconnected"
    result = {
        PREFIX + slug: ModelProviderConfig(
            kind="chatgpt", model=slug, provider=f"ChatGPT · {label}",
            base_url="https://api.openai.com", max_retries=0,
        )
        for slug, label in models.items()
    }

    from .codex_device import PREFIX as DEVICE, catalog

    device = catalog(data)
    if default.startswith(DEVICE):
        device.setdefault(default[len(DEVICE):], "Disconnected")
    for slug, label in device.items():
        result[DEVICE + slug] = ModelProviderConfig(
            kind="chatgpt-device", model=slug, provider=f"ChatGPT · Codex · {label}", max_retries=0,
        )
    return result


def _metadata(client: httpx.Client, field: str) -> str:
    doc = client.get(AUTH + "/.well-known/openid-configuration").raise_for_status().json()
    url = doc[field]
    if doc["issuer"] != AUTH or not url.startswith(AUTH + "/"):
        raise PlanError("Unexpected OpenAI discovery metadata.")
    return url


def _identity(client: httpx.Client, token: str, issued: str, nonce: str) -> str:
    keys = client.get(_metadata(client, "jwks_uri")).raise_for_status().json()
    key = jwt.PyJWKSet.from_dict(keys)[jwt.get_unverified_header(token)["kid"]]
    claims = jwt.decode(token, key.key, algorithms=["RS256"], issuer=AUTH, audience=issued,
                        options={"require": ["exp", "sub", "nonce"]})
    if claims["nonce"] != nonce or not claims["sub"]:
        raise PlanError("ChatGPT identity verification failed.")
    return claims["sub"]


def _authorize(record: Record) -> Record:
    state, nonce, verifier = (secrets.token_urlsafe(48) for _ in range(3))
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
    result: dict[str, str] = {}

    class Callback(BaseHTTPRequestHandler):
        timeout = 3  # browsers can preconnect before sending the actual redirect

        def log_message(self, *args: Any) -> None:
            pass  # request paths contain authorization codes

        def do_GET(self) -> None:
            uri = urlsplit(self.path)
            params = parse_qs(uri.query)
            if uri.path != "/auth/callback" or params.get("state") != [state]:
                self.send_error(400, "Invalid callback")
                return
            result.update({k: v[0] for k, v in params.items() if len(v) == 1})
            self.send_response(200)
            self.send_header("Content-Type", "text/plain")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Referrer-Policy", "no-referrer")
            self.end_headers()
            self.wfile.write(b"Return to LEO to check the sign-in result.")

    with HTTPServer(("127.0.0.1", 0), Callback) as server:
        redirect = f"http://127.0.0.1:{server.server_port}/auth/callback"
        params = dict(client_id=record.get("client_id", DYNAMIC), response_type="code",
                      redirect_uri=redirect, resource=RESOURCE, ext_agent_host_id=record["host"],
                      scope=f"openid profile email offline_access resource.invoke {DIRECT}",
                      state=state, nonce=nonce, code_challenge=challenge, code_challenge_method="S256")
        if "client_id" not in record:
            params["agent_name_hint"] = "LEO Agent"
        elif record.get("id_token"):
            params["id_token_hint"] = record["id_token"]
        if not webbrowser.open(AUTH + "/api/accounts/authorize?" + urlencode(params)):
            raise PlanError("Open LEO on a host with a system browser to sign in.")
        deadline = time.monotonic() + 180
        while not result and time.monotonic() < deadline:
            server.timeout = 1
            server.handle_request()
    if "error" in result or not result.get("code"):
        raise PlanError("ChatGPT sign-in was cancelled or timed out.")
    issued = result.get("client_id", record.get("client_id"))
    if not issued or issued == DYNAMIC or issued != record.get("client_id", issued):
        raise PlanError("Unexpected ChatGPT registration.")
    return dict(client_id=issued, code=result["code"], code_verifier=verifier,
                redirect_uri=redirect, nonce=nonce)


def _exchange(client: httpx.Client, root: Path, record: Record, **fields: str) -> None:
    nonce = fields.pop("nonce", None)
    grant = "authorization_code" if nonce else "refresh_token"
    response = client.post(TOKEN, data=dict(grant_type=grant, resource=RESOURCE, **fields))
    if response.status_code in (400, 401, 403):
        raise PlanError("ChatGPT authorization expired or was denied. Sign in again on the LEO host.")
    tokens = response.raise_for_status().json()
    if nonce:
        sub = _identity(client, tokens["id_token"], fields["client_id"], nonce)
        if sub != record.get("sub", sub):
            raise PlanError("ChatGPT account changed. Disconnect first.")
        record.update(client_id=fields["client_id"], sub=sub, id_token=tokens["id_token"])
    scope = tokens.get("scope", "" if nonce else record.get("scope", ""))
    record.update(scope=scope, access_token=tokens["access_token"],
                  refresh_token=tokens.get("refresh_token", record.get("refresh_token")),
                  expires=time.time() + int(tokens["expires_in"]))
    if DIRECT not in scope.split():
        record.pop("models", None)
    _save(root, record)
    if DIRECT not in scope.split():
        raise PlanError("ChatGPT plan usage was not granted. Sign in and enable plan usage.")


def manage(data: Path, action: str, *, model: str = "", rejected: str = "") -> Any:
    """Serialize rotating refresh tokens across processes, including CLI and gateway."""
    if action not in {"login", "refresh", "logout", "token"}:
        raise PlanError("Unknown ChatGPT operation.")
    root = _directory(data)
    try:
        root.mkdir(mode=0o700, parents=True, exist_ok=True)
        attempt = None
        if action == "login":
            with FileLock(root / "lock", timeout=20):
                before = _read(root)
                if not before:
                    before = {"host": uuid.uuid4().urn}
                    _save(root, before)
            attempt = _authorize(before)
        with FileLock(root / "lock", timeout=30), httpx.Client(trust_env=False, timeout=15) as client:
            record = _read(root)
            if action == "logout":
                try:
                    if record.get("refresh_token"):
                        endpoint = _metadata(client, "revocation_endpoint")
                        for attempt_no in range(2):
                            try:
                                client.post(endpoint, data={
                                    "token": record["refresh_token"], "token_type_hint": "refresh_token",
                                    "client_id": record["client_id"],
                                }).raise_for_status()
                                break
                            except httpx.HTTPError:
                                if attempt_no:
                                    raise
                                time.sleep(0.5)
                except (httpx.HTTPError, PlanError, KeyError, ValueError):
                    raise PlanError(
                        "Disconnected locally. Remote revocation was not confirmed. "
                        "Remove LEO in ChatGPT Settings."
                    ) from None
                finally:
                    _save(root, {"host": record.get("host", uuid.uuid4().urn)})
                return []
            if attempt:
                if before != record:
                    raise PlanError("ChatGPT connection changed. Please retry sign-in.")
                _exchange(client, root, record, **attempt)
            if DIRECT not in record.get("scope", "").split():
                raise PlanError("Sign in with ChatGPT on the LEO host under Models.")
            if action == "token" and model not in record.get("models", {}):
                raise PlanError("ChatGPT model unavailable. Refresh models and select one with /model.")
            if record["expires"] <= time.time() + 90 or rejected == record["access_token"]:
                if not record.get("refresh_token"):
                    raise PlanError("Sign in with ChatGPT again on the LEO host.")
                _exchange(client, root, record, client_id=record["client_id"],
                          refresh_token=record["refresh_token"])
            if action == "token":
                return record["access_token"]
            response = client.get(RESOURCE + "/models", headers={
                "Authorization": "Bearer " + record["access_token"],
            }).raise_for_status()
            record["models"] = {
                item["slug"]: item.get("display_name") or item["slug"]
                for item in response.json()["models"]
                if item.get("visibility") == "list" and re.fullmatch("[a-z0-9][a-z0-9._-]*", item["slug"])
            }
            _save(root, record)
            return [PREFIX + slug for slug in record["models"]]
    except (httpx.HTTPError, jwt.PyJWTError, KeyError, TypeError, ValueError, OSError, Timeout, webbrowser.Error):
        raise PlanError("ChatGPT connection failed. Check connectivity and retry on the host.") from None
