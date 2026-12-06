"""Matrix client setup: credentials file (mode 600), login, account registration helper."""

import json
import os
import secrets
import stat
from pathlib import Path

import aiohttp
from nio import AsyncClient, AsyncClientConfig, LoginResponse

from ..config import Settings


class CredentialsError(RuntimeError):
    pass


def write_credentials(path: Path, creds: dict) -> None:
    """Write the JSON credentials with mode 600 (atomic replace). Never logs contents."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(creds, f)
    tmp.replace(path)


def load_credentials(path: Path) -> dict:
    try:
        mode = stat.S_IMODE(path.stat().st_mode)
    except OSError as e:
        raise CredentialsError(f"credentials file {path} unreadable: {e.strerror}") from e
    if mode & 0o077:
        raise CredentialsError(f"credentials file {path} must be mode 600 (is {mode:o})")
    creds = json.loads(path.read_text())
    if "user_id" not in creds or not (creds.get("access_token") or creds.get("password")):
        raise CredentialsError(f"{path} needs user_id and access_token or password")
    return creds


async def make_client(settings: Settings) -> AsyncClient:
    """Logged-in client with a persistent crypto store. Uses the token if present, else logs
    in with the password once and saves the resulting token + device id."""
    path = settings.matrix_credentials_path
    creds = load_credentials(path)
    store = settings.matrix_store_dir
    store.mkdir(parents=True, exist_ok=True)
    cfg = AsyncClientConfig(store_sync_tokens=True, encryption_enabled=True)
    if creds.get("access_token") and creds.get("device_id"):
        client = AsyncClient(
            settings.matrix_homeserver, creds["user_id"], device_id=creds["device_id"],
            store_path=str(store), config=cfg,
        )  # fmt: skip
        client.restore_login(creds["user_id"], creds["device_id"], creds["access_token"])
        return client
    if not creds.get("password"):
        raise CredentialsError("access_token given without device_id and no password to log in")
    client = AsyncClient(
        settings.matrix_homeserver, creds["user_id"], device_id=creds.get("device_id"),
        store_path=str(store), config=cfg,
    )  # fmt: skip
    resp = await client.login(creds["password"], device_name="reeldex-bot")
    if not isinstance(resp, LoginResponse):
        await client.close()
        raise CredentialsError(f"login failed: {getattr(resp, 'message', resp)}")
    write_credentials(
        path, {**creds, "device_id": resp.device_id, "access_token": resp.access_token}
    )
    return client


async def register_account(
    homeserver: str, localpart: str, reg_token: str, display: str = "reeldex"
) -> dict:
    """Register via the registration-token UIA flow (nio's helper does not echo the session).
    Returns credentials ({user_id, device_id, access_token, password})."""
    password = secrets.token_hex(16)
    url = f"{homeserver.rstrip('/')}/_matrix/client/v3/register"
    async with aiohttp.ClientSession() as http:
        async with http.post(url, json={"username": localpart, "password": password}) as resp:
            first = await resp.json()
        session = first.get("session")
        if not session:
            raise CredentialsError(f"registration not available: {first.get('error', first)}")
        body = {
            "username": localpart, "password": password,
            "initial_device_display_name": display,
            "auth": {"type": "m.login.registration_token", "token": reg_token, "session": session},
        }  # fmt: skip
        async with http.post(url, json=body) as resp:
            r = await resp.json()
    if "access_token" not in r:
        raise CredentialsError(f"register failed: {r.get('error', r.get('errcode', 'unknown'))}")
    return {
        "user_id": r["user_id"], "device_id": r["device_id"],
        "access_token": r["access_token"], "password": password,
    }  # fmt: skip
