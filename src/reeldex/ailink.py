"""Expiring read-only links that a public AI (ChatGPT, Claude.ai, ...) can open once.

reeldex only SIGNS links here. It never verifies them: nginx's `secure_link` module (an established,
maintained component, deploy/ai-link/nginx.conf) checks the signature and the expiry in front of
the export listener and answers 403 (bad signature) or 410 (expired) itself.

Link: <base>/api/retrieve/<user id>/<ref>,<ref>?e=<unix expiry>&s=<signature>
Signature: base64url(md5("<expiry><path> <secret>")) without padding, exactly what nginx computes
from `secure_link_md5 "$secure_link_expires$uri $ai_link_secret"`. The secret comes last, so the
md5 length-extension trick cannot append to the signed path.

The secret file holds one nginx line, `set $ai_link_secret "<hex>";`, which nginx includes as is;
`new_secret_file` writes it and `read_secret` takes the hex value back out for signing.
"""

import base64
import hashlib
import os
import re
import secrets
import time
import uuid
from pathlib import Path

MAX_REFS = 20
_LINE_RE = re.compile(r'set \$ai_link_secret "([0-9a-f]{64})";\s*')
_REF_RE = re.compile(r"rx-[a-z0-9]{6}")


def new_secret_file(path: Path) -> None:
    """Write a new random secret (256 bits) in nginx syntax, mode 600, atomically."""
    tmp = path.with_name(f".{path.name}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(f'set $ai_link_secret "{secrets.token_hex(32)}";\n')
    tmp.replace(path)


def read_secret(path: Path) -> str:
    m = _LINE_RE.fullmatch(path.read_text())
    if not m:
        raise ValueError(f"{path}: not an ai-link secret file")
    return m.group(1)


def signed_path(
    user_id: uuid.UUID, refs: list[str], secret: str, ttl_s: int, now: float | None = None
) -> str:
    """Path and query of a link to these refs of this user, valid for ttl_s seconds."""
    if not refs or len(refs) > MAX_REFS or not all(_REF_RE.fullmatch(r) for r in refs):
        raise ValueError("refs must be 1-20 normalized refs (rx-xxxxxx)")
    if ttl_s <= 0:
        raise ValueError("ttl_s must be positive")
    expires = int(now if now is not None else time.time()) + int(ttl_s)
    path = f"/api/retrieve/{uuid.UUID(str(user_id))}/{','.join(refs)}"
    digest = hashlib.md5(f"{expires}{path} {secret}".encode(), usedforsecurity=False).digest()
    sig = base64.urlsafe_b64encode(digest).rstrip(b"=").decode()
    return f"{path}?e={expires}&s={sig}"
