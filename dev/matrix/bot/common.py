"""Shared helpers: register (registration token) or log in a nio client with a persistent crypto store."""
import json, os, pathlib
from nio import AsyncClient, AsyncClientConfig

BASE = pathlib.Path(__file__).resolve().parent.parent
HS = os.environ.get("MATRIX_HS", "http://127.0.0.1:18008")
DOMAIN = "reeldex.local"
SECRETS = BASE / "secrets"


async def make_client(name: str, store_dir: pathlib.Path) -> AsyncClient:
    """name: localpart. Credentials cached in secrets/<name>.json (gitignored)."""
    store_dir.mkdir(parents=True, exist_ok=True)
    cred_path = SECRETS / f"{name}.json"
    cfg = AsyncClientConfig(store_sync_tokens=True, encryption_enabled=True)
    if cred_path.exists():
        c = json.loads(cred_path.read_text())
        client = AsyncClient(HS, c["user_id"], device_id=c["device_id"], store_path=str(store_dir), config=cfg)
        client.restore_login(c["user_id"], c["device_id"], c["access_token"])
        return client
    client = AsyncClient(HS, f"@{name}:{DOMAIN}", store_path=str(store_dir), config=cfg)
    pw = os.urandom(12).hex()
    token = (SECRETS / "reg_token").read_text().strip()
    # plain UIA registration-token flow against the homeserver's own API (nio's helpers don't echo the session)
    import aiohttp
    async with aiohttp.ClientSession() as http:
        url = f"{HS}/_matrix/client/v3/register"
        async with http.post(url, json={"username": name, "password": pw}) as resp:
            session = (await resp.json())["session"]
        async with http.post(url, json={"username": name, "password": pw, "initial_device_display_name": f"reeldex-{name}",
                "auth": {"type": "m.login.registration_token", "token": token, "session": session}}) as resp:
            r = await resp.json()
    if "access_token" not in r:
        raise SystemExit(f"register failed: {r}")
    class R: pass
    R.user_id, R.device_id, R.access_token = r["user_id"], r["device_id"], r["access_token"]
    r = R
    cred_path.write_text(json.dumps({"user_id": r.user_id, "device_id": r.device_id,
                                     "access_token": r.access_token, "password": pw}))
    cred_path.chmod(0o600)
    client.restore_login(r.user_id, r.device_id, r.access_token)
    client.store_path = str(store_dir)
    client.load_store()
    return client
