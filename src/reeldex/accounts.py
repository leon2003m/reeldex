"""External identities -> reeldex users, shared by the web app, the bots and the CLI.

A user is found only through an identity the channel guarantees (see migration 0014). Email
addresses, usernames and `users.name` are labels and never decide who somebody is.
"""

import hashlib
import json
import re
import uuid

from . import db, purge

WEB, MATRIX, TELEGRAM = "web", "matrix", "telegram"

_COLUMNS = "u.id, u.name, u.display_name, u.disabled_at, u.language, u.avatar_token"
# Keycloak subjects are UUIDs, or f:<provider>:<id> for unimported federated users. No "@": if the
# proxy were ever reconfigured to send an email here, logins fail instead of keying on the email.
_SUBJECT = re.compile(r"[A-Za-z0-9._:-]{1,255}")


def valid_subject(subject: str) -> bool:
    return _SUBJECT.fullmatch(subject) is not None


def find_identity(conn, channel: str, identity: str) -> dict | None:
    return conn.execute(
        f"SELECT {_COLUMNS} FROM user_identities i JOIN users u ON u.id = i.user_id "  # noqa: S608
        "WHERE i.channel = %s AND i.identity = %s",
        (channel, identity),
    ).fetchone()


def find_by_name(conn, name: str) -> dict | None:
    return conn.execute(
        f"SELECT {_COLUMNS} FROM users u WHERE u.name = %s", (name,)  # noqa: S608
    ).fetchone()  # fmt: skip


def provision_web(conn, subject: str, username: str | None) -> dict:
    """The account of a Keycloak subject, created empty on first login. Commits on `conn`.

    The generated name carries a hash of the subject, so it can never land on an existing user
    (a Keycloak username of "leon" gets its own account, not leon's).
    """
    # a page and its assets arrive together on the first login
    db.xact_lock(conn, f"identity:web:{subject}")
    row = find_identity(conn, WEB, subject)
    if row is None:
        label = "".join(c for c in (username or "") if c.isprintable()).strip()[:64] or None
        slug = re.sub(r"[^a-z0-9]+", "-", (label or "").lower()).strip("-")[:32] or "user"
        uid = db.new_id()
        conn.execute(
            "INSERT INTO users (id, name, display_name) VALUES (%s, %s, %s)",
            (uid, f"{slug}-{hashlib.sha256(subject.encode()).hexdigest()[:8]}", label),
        )
        conn.execute(
            "INSERT INTO user_identities (channel, identity, user_id) VALUES (%s, %s, %s)",
            (WEB, subject, uid),
        )
        row = find_identity(conn, WEB, subject)
    conn.commit()
    return row


def delete_account(conn, user_id: uuid.UUID) -> bool:
    """Delete a user and everything they own, in the caller's transaction (the caller commits).

    One DELETE of the user row does it: every table cascades from it (migration 0015). What
    lives outside the database is queued in `purge_items` for the worker, in the same
    transaction, so it is either all done or nothing is. False if the user is already gone.
    """
    row = conn.execute("SELECT id FROM users WHERE id = %s FOR UPDATE", (user_id,)).fetchone()
    if row is None:  # also holds off a capture that is inserting a source for this user
        return False
    for r in conn.execute("SELECT id FROM sources WHERE user_id = %s", (user_id,)).fetchall():
        purge.enqueue(conn, "media_dir", r["id"])
        purge.enqueue(conn, "vault_note", r["id"])
    for r in conn.execute("SELECT id FROM entries WHERE user_id = %s", (user_id,)).fetchall():
        purge.enqueue(conn, "vault_note", r["id"])
    for r in conn.execute(
        "SELECT DISTINCT external_id FROM memory_sync "
        "WHERE user_id = %s AND external_id IS NOT NULL",
        (user_id,),
    ).fetchall():
        purge.enqueue(conn, "memory_doc", r["external_id"])
    conn.execute("DELETE FROM users WHERE id = %s", (user_id,))
    return True


# ---- operator and bot side: linking identities, listing, disabling ----------------------------

CHANNELS = (WEB, MATRIX, TELEGRAM)


class AccountError(Exception):
    """A request for an account that does not exist, is disabled, or an identity conflict.
    The message is meant for the operator or the log."""


def check_identity(channel: str, identity: str) -> str:
    """The identity in its canonical form for `channel`; raises AccountError if malformed."""
    identity = (identity or "").strip()
    if channel not in CHANNELS:
        raise AccountError(f"unknown channel {channel!r}; want one of {', '.join(CHANNELS)}")
    if channel == WEB and not valid_subject(identity):
        raise AccountError("a web identity is the Keycloak subject (a UUID), never an email")
    if channel == MATRIX and not (identity.startswith("@") and ":" in identity):
        raise AccountError("a Matrix identity looks like @user:server")
    if channel == TELEGRAM and not (identity.isascii() and identity.isdigit()
                                    and int(identity) > 0):
        raise AccountError("a Telegram identity is the numeric user id, not the username")
    return identity


def link(conn, name: str, channel: str, identity: str) -> tuple[uuid.UUID, bool]:
    """Link an identity to the user `name` (created if missing). Returns (user id, newly linked).

    Refuses an identity that is already linked to a different user: moving a link is `unlink`
    followed by `link`, never an overwrite. Linking it again to the same user does nothing.
    Does not commit.
    """
    identity = check_identity(channel, identity)
    holder = find_identity(conn, channel, identity)
    if holder is not None:
        if holder["name"] != name:
            raise AccountError(
                f"{channel} identity {identity} is already linked to {holder['name']}"
            )
        return holder["id"], False
    uid = db.get_or_create_user(conn, name)
    conn.execute(
        "INSERT INTO user_identities (channel, identity, user_id) VALUES (%s, %s, %s) "
        "ON CONFLICT DO NOTHING",
        (channel, identity, uid),
    )
    again = find_identity(conn, channel, identity)
    if again is None or again["id"] != uid:  # lost a race against another link of the same identity
        raise AccountError(f"{channel} identity {identity} is already linked to another user")
    return uid, True


def unlink(conn, channel: str, identity: str) -> bool:
    """Remove a link (the user and its data stay). True if there was one. Does not commit."""
    cur = conn.execute(
        "DELETE FROM user_identities WHERE channel = %s AND identity = %s",
        (channel, (identity or "").strip()),
    )
    return cur.rowcount > 0


def set_disabled(conn, name: str, disabled: bool) -> bool:
    """Disable or enable a user by name. False if there is no such user. Does not commit."""
    cur = conn.execute(
        "UPDATE users SET disabled_at = CASE WHEN %s THEN COALESCE(disabled_at, now()) END "
        "WHERE name = %s",
        (disabled, name),
    )
    return cur.rowcount > 0


def list_users(conn) -> list[dict]:
    """name, display_name, disabled_at, identities ([(channel, identity)]), sources (count)."""
    if db.is_sqlite(conn):
        ident = ("COALESCE((SELECT json_group_array(json_array(channel, identity)) FROM "
                 "(SELECT channel, identity FROM user_identities i WHERE i.user_id = u.id "
                 "ORDER BY channel, identity)), '[]')")
    else:
        ident = ("COALESCE((SELECT jsonb_agg(jsonb_build_array(i.channel, i.identity) "
                 "ORDER BY i.channel, i.identity) FROM user_identities i "
                 "WHERE i.user_id = u.id), '[]'::jsonb)")
    rows = conn.execute(
        f"SELECT u.name, u.display_name, u.disabled_at, {ident} AS identities, "  # noqa: S608
        "  (SELECT count(*) FROM sources s WHERE s.user_id = u.id) AS sources "
        "FROM users u ORDER BY u.created_at, u.name"
    ).fetchall()
    for r in rows:
        if isinstance(r["identities"], str):  # SQLite: an expression column is JSON text
            r["identities"] = json.loads(r["identities"])
    return rows


def _seed_key(channel: str, identity: str) -> str:
    return hashlib.sha256(f"{channel}:{identity}".encode()).hexdigest()


def seed_identities(conn, channel: str, pairs: dict) -> int:
    """Link env allowlist entries ({identity: user name}) that were never seeded. An identity
    that already has a link keeps it, whatever the allowlist says, and an identity seeded
    once is never seeded again: deleting that user must not bring the account back on the
    next start. Commits; returns how many links were added."""
    added = 0
    for identity, name in pairs.items():
        ident = str(identity)
        key = _seed_key(channel, ident)
        if find_identity(conn, channel, ident) is None:
            seen = conn.execute(
                "SELECT 1 FROM seeded_identities WHERE key_hash = %s", (key,)
            ).fetchone()
            if seen is not None:
                continue
            try:
                _uid, new = link(conn, name, channel, ident)
            except AccountError:
                conn.rollback()
                continue
            added += new
        conn.execute(
            "INSERT INTO seeded_identities (key_hash) VALUES (%s) ON CONFLICT DO NOTHING", (key,)
        )
        conn.commit()
    return added


def active_name(conn, channel: str, identity: str) -> str | None:
    """The user name behind a channel identity, or None if unknown or disabled."""
    row = find_identity(conn, channel, str(identity))
    if row is None or row["disabled_at"] is not None:
        return None
    return row["name"]
