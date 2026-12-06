"""The per-person login of the calendar service (Radicale).

reeldex only creates the random secret and stores its bcrypt hash, made by the `bcrypt` library.
Nothing here checks a password: Radicale, an established server in its own container, verifies
every login against the logins file written below. The file is derived from `calendar_accounts`
and contains only accounts that may sign in, so a removed or disabled person loses access with
the next write (right away from the web app, within a minute from the worker).
"""

import fcntl
import logging
import os
import secrets
import uuid
from pathlib import Path
from typing import TYPE_CHECKING

import bcrypt

from .config import Settings

if TYPE_CHECKING:
    import psycopg

logger = logging.getLogger(__name__)

_ALPHABET = "abcdefghijklmnopqrstuvwxyz234567"  # migration 0024 checks exactly this form
USERS_FILE = "htpasswd"  # deploy/radicale/config, htpasswd_filename


def new_username() -> str:
    return "rx" + "".join(secrets.choice(_ALPHABET) for _ in range(12))


def new_token() -> str:
    """256 random bits, 43 characters (bcrypt takes at most 72 bytes)."""
    return secrets.token_urlsafe(32)


def _hash(token: str) -> str:
    return bcrypt.hashpw(token.encode("ascii"), bcrypt.gensalt()).decode("ascii")


def status(conn: psycopg.Connection, user_id: uuid.UUID) -> dict | None:
    return conn.execute(
        "SELECT username, created_at, rotated_at FROM calendar_accounts WHERE user_id = %s",
        (user_id,),
    ).fetchone()


def create(conn: psycopg.Connection, user_id: uuid.UUID) -> tuple[str, str] | None:
    """A new login. None when the person already has one (a double click must not replace the
    token just shown). The caller commits."""
    token = new_token()
    row = conn.execute(
        "INSERT INTO calendar_accounts (user_id, username, token_hash) VALUES (%s, %s, %s) "
        "ON CONFLICT (user_id) DO NOTHING RETURNING username",
        (user_id, new_username(), _hash(token)),
    ).fetchone()
    return (row["username"], token) if row else None


def rotate(conn: psycopg.Connection, user_id: uuid.UUID) -> tuple[str, str] | None:
    """A new token under the same username. None when there is no login. The caller commits."""
    token = new_token()
    row = conn.execute(
        "UPDATE calendar_accounts SET token_hash = %s, rotated_at = now() "
        "WHERE user_id = %s RETURNING username",
        (_hash(token), user_id),
    ).fetchone()
    return (row["username"], token) if row else None


def remove(conn: psycopg.Connection, user_id: uuid.UUID) -> bool:
    """The caller commits."""
    return conn.execute(
        "DELETE FROM calendar_accounts WHERE user_id = %s RETURNING user_id", (user_id,)
    ).fetchone() is not None  # fmt: skip


def render_users(conn: psycopg.Connection) -> str:
    """htpasswd lines of everyone who may sign in. Both columns are constrained or library made
    (no colon, no line break)."""
    rows = conn.execute(
        "SELECT a.username, a.token_hash FROM calendar_accounts a JOIN users u ON u.id = a.user_id "
        "WHERE u.disabled_at IS NULL ORDER BY a.username"
    ).fetchall()
    return "".join(f"{r['username']}:{r['token_hash']}\n" for r in rows)


def write_users_file(conn: psycopg.Connection, settings: Settings) -> bool:
    """Bring the logins file in line with committed state; True when it changed. Call it with
    nothing uncommitted on `conn`.

    Web app and worker both write it: the lock makes the database read and the replace one step,
    so an older state can never overwrite a newer one (a rotated token must not come back). The
    file is replaced atomically, and left alone when nothing changed."""
    folder = Path(settings.calendar_users_dir)
    target = folder / USERS_FILE
    tmp = folder / f".{USERS_FILE}.tmp"
    with (folder / ".lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        text = render_users(conn)
        conn.rollback()  # no transaction left open while the caller goes on
        try:
            if target.read_text("ascii") == text:
                return False
        except FileNotFoundError:
            pass
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o640)
        with os.fdopen(fd, "w", encoding="ascii") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        tmp.replace(target)
    return True
