"""SQL for the Ask page's chats (tables ask_chats, ask_messages; migration 0012).

This is the only place in the web app that writes. The functions that change data (`create_chat`,
`add_message`, `delete_chat`) must be given a connection from `app.write_conn`; the readers work
with the normal read-only connection. Every statement is scoped by user_id.
"""

import uuid

from .. import db
from ..db import Jsonb

TITLE_MAX = 60


def make_title(question: str) -> str:
    """Chat title from the first question: whitespace collapsed, cut at a word boundary."""
    t = " ".join(question.split())
    if len(t) <= TITLE_MAX:
        return t or "Chat"
    cut = t[:TITLE_MAX].rsplit(" ", 1)[0] or t[:TITLE_MAX]
    return cut.rstrip(" ,.;:-") + "…"


def create_chat(conn, uid, title: str) -> uuid.UUID:
    cid = db.new_id()
    conn.execute("INSERT INTO ask_chats (id, user_id, title) VALUES (%s, %s, %s)",
                 (cid, uid, title))  # fmt: skip
    return cid


def add_message(conn, uid, chat_id: uuid.UUID, role: str, content: dict) -> uuid.UUID:
    """Append a message to one of the user's chats (a foreign chat id inserts nothing)."""
    mid = db.new_id()
    row = conn.execute(
        "INSERT INTO ask_messages (id, chat_id, user_id, role, content) "
        "SELECT %s, c.id, c.user_id, %s, %s FROM ask_chats c WHERE c.id = %s AND c.user_id = %s "
        "RETURNING id",
        (mid, role, Jsonb(content), chat_id, uid),
    ).fetchone()
    if not row:
        raise LookupError("chat not found")
    conn.execute("UPDATE ask_chats SET updated_at = now() WHERE id = %s AND user_id = %s",
                 (chat_id, uid))  # fmt: skip
    return mid


def delete_chat(conn, uid, chat_id: uuid.UUID) -> bool:
    cur = conn.execute("DELETE FROM ask_chats WHERE id = %s AND user_id = %s", (chat_id, uid))
    return cur.rowcount > 0


def list_chats(conn, uid, limit: int = 30) -> list[dict]:
    return conn.execute(
        "SELECT id, title, updated_at FROM ask_chats WHERE user_id = %s "
        "ORDER BY updated_at DESC, id DESC LIMIT %s",
        (uid, limit),
    ).fetchall()


def get_chat(conn, uid, chat_id: uuid.UUID) -> dict | None:
    return conn.execute(
        "SELECT id, title, updated_at FROM ask_chats WHERE id = %s AND user_id = %s",
        (chat_id, uid),
    ).fetchone()


def chat_messages(conn, uid, chat_id: uuid.UUID, limit: int = 200) -> list[dict]:
    """Oldest first (the newest `limit` messages)."""
    rows = conn.execute(
        "SELECT id, role, content, created_at FROM ask_messages WHERE chat_id = %s "
        "AND user_id = %s ORDER BY seq DESC LIMIT %s",
        (chat_id, uid, limit),
    ).fetchall()
    return rows[::-1]


def recent_chat(conn, uid) -> dict | None:
    """Restart fallback: newest chat by last message, without reading any message content."""
    return conn.execute(
        "SELECT c.id FROM ask_chats c JOIN ask_messages m "
        "ON m.chat_id = c.id AND m.user_id = c.user_id WHERE c.user_id = %s "
        "GROUP BY c.id HAVING max(m.created_at) > now() - interval '30 minutes' "
        "ORDER BY max(m.created_at) DESC, c.id DESC LIMIT 1",
        (uid,),
    ).fetchone()


def get_answer(conn, uid, chat_id: uuid.UUID, message_id: uuid.UUID) -> dict | None:
    """One assistant message of the user's chat as {"content", "question", "title"}, or None
    (also for another user's ids). `question` is the user message just before it."""
    row = conn.execute(
        "SELECT m.content, m.seq, c.title FROM ask_messages m JOIN ask_chats c "
        "ON c.id = m.chat_id AND c.user_id = m.user_id WHERE m.id = %s AND m.chat_id = %s "
        "AND m.user_id = %s AND m.role = 'assistant'",
        (message_id, chat_id, uid),
    ).fetchone()
    if not row:
        return None
    q = conn.execute(
        "SELECT content FROM ask_messages WHERE chat_id = %s AND user_id = %s AND role = 'user' "
        "AND seq < %s ORDER BY seq DESC LIMIT 1",
        (chat_id, uid, row["seq"]),
    ).fetchone()
    qc = (q["content"] if q else None) or {}
    return {"content": row["content"] or {}, "title": row["title"],
            "question": str(qc.get("text") or "") if isinstance(qc, dict) else ""}
