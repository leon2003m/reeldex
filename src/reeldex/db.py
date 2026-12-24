"""Database access and migrations. Backend by `database_url` scheme: `postgresql://` is
psycopg 3 (default, unchanged), `sqlite:///path` is the adapter in sqlite_db.py (see its docstring
for the dialect rules). Call sites hold a connection of either kind and write PG-dialect SQL;
where a statement genuinely differs they branch once on `is_sqlite(conn)`."""

import contextlib
import logging
import struct
import time
import uuid
from contextlib import contextmanager
from importlib import resources

from . import sqlite_db
from .config import Settings

log = logging.getLogger("reeldex.migrate")

# psycopg is optional: a SQLite-only install (the serverless app) never imports it.
try:
    import psycopg
    from psycopg.rows import dict_row
    from psycopg.types.json import Jsonb
except ImportError:  # pragma: no cover - exercised by the psycopg-blocked import check
    psycopg = None  # type: ignore[assignment]

    class Jsonb:  # type: ignore[no-redef]
        """Stand-in for psycopg's Jsonb: marks a value to be stored as JSON (the SQLite adapter
        reads `.obj`)."""

        def __init__(self, obj):
            self.obj = obj

# What a failed UNIQUE / PRIMARY KEY insert raises, on either backend: `except UNIQUE_VIOLATION`.
# DB_ERROR: any database error (psycopg.Error / sqlite3.Error), for `except db.DB_ERROR`.
UNIQUE_VIOLATION: tuple = (sqlite_db.UniqueViolation,)
DB_ERROR: tuple = (sqlite_db.sqlite3.Error,)
if psycopg is not None:
    UNIQUE_VIOLATION = (psycopg.errors.UniqueViolation, *UNIQUE_VIOLATION)
    DB_ERROR = (psycopg.Error, *DB_ERROR)


try:
    from psycopg_pool import PoolTimeout
except ImportError:  # pragma: no cover
    PoolTimeout = sqlite_db.PoolTimeout  # type: ignore[misc,assignment]


def is_sqlite_url(url: str) -> bool:
    return url.startswith("sqlite:")


def is_sqlite(conn) -> bool:
    """True for a connection from `connect` on a sqlite:// URL."""
    return isinstance(conn, sqlite_db.SqliteConnection)


def xact_lock(conn, key: str, salt: int = 0) -> None:
    """Serialise concurrent transactions on `key` until the transaction ends. PG: an advisory
    transaction lock; SQLite: take the (single) write lock now."""
    if is_sqlite(conn):
        conn.begin_write()
    else:
        conn.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, %s))", (key, salt))


def vector_param(conn, v: list[float]):
    """An embedding as a bound parameter for `entries.embedding` (call sites keep `%s::vector`):
    pgvector's text literal on PG, packed float32 bytes on SQLite (see `unpack_vector`)."""
    if is_sqlite(conn):
        return struct.pack(f"<{len(v)}f", *v)
    return "[" + ",".join(f"{x:.7g}" for x in v) + "]"


def unpack_vector(blob: bytes) -> list[float]:
    """The SQLite `entries.embedding` BLOB back to floats (cosine similarity is done in Python
    there: a personal dataset is small, so no vector extension is needed)."""
    return list(struct.unpack(f"<{len(blob) // 4}f", blob))


def new_id() -> uuid.UUID:
    """uuidv7 (time-ordered). Generated in Python so PG version does not matter."""
    return uuid.uuid7()


def connect(settings: Settings, autocommit: bool = False):
    if is_sqlite_url(settings.database_url):
        return sqlite_db.connect(settings.database_url, autocommit=autocommit)
    return psycopg.connect(settings.database_url, row_factory=dict_row, autocommit=autocommit)


def make_pool(settings: Settings, max_size: int = 10, timeout: float = 3.0):
    """Connection pool for the web app (the CLI and worker keep plain `connect`).

    Fail-soft: opening never blocks (open(wait=False)), a down Postgres makes `connection()` raise
    PoolTimeout after `timeout` seconds, and the pool keeps reconnecting in the background, so it
    recovers on its own. Connections are health-checked on checkout (stale ones after a Postgres
    restart are replaced), and a connection returned mid-transaction is rolled back by the pool.
    """
    if is_sqlite_url(settings.database_url):
        return sqlite_db.SqlitePool(settings.database_url, max_size=max_size)
    from psycopg_pool import ConnectionPool

    pool = ConnectionPool(
        settings.database_url, min_size=2, max_size=max_size, open=False, timeout=timeout,
        reconnect_timeout=30.0, check=ConnectionPool.check_connection,
        kwargs={"row_factory": dict_row, "autocommit": False}, name="reeldex-web",
    )
    pool.open(wait=False)
    return pool


@contextmanager
def transaction(settings: Settings):
    conn = connect(settings)
    try:
        yield conn
        conn.commit()
    except BaseException:
        conn.rollback()
        raise
    finally:
        conn.close()


def get_or_create_user(conn, name: str) -> uuid.UUID:
    row = conn.execute(
        "INSERT INTO users (id, name) VALUES (%s, %s) "
        "ON CONFLICT (name) DO UPDATE SET name = EXCLUDED.name RETURNING id",
        (new_id(), name),
    ).fetchone()
    return row["id"]


def _migration_files() -> list[tuple[str, str]]:
    root = resources.files("reeldex") / "migrations"
    files = sorted((p for p in root.iterdir() if p.name.endswith(".sql")), key=lambda p: p.name)
    return [(p.name.removesuffix(".sql"), p.read_text(encoding="utf-8")) for p in files]


def migrate(settings: Settings) -> list[str]:
    """Apply pending numbered SQL migrations; idempotent. Returns versions applied."""
    if is_sqlite_url(settings.database_url):
        return sqlite_db.migrate(settings.database_url)
    applied: list[str] = []
    conn = connect(settings, autocommit=True)
    try:
        conn.execute("SELECT pg_advisory_lock(727301)")
        conn.execute(
            "CREATE TABLE IF NOT EXISTS schema_migrations ("
            "version text PRIMARY KEY, applied_at timestamptz NOT NULL DEFAULT now())"
        )
        done = {r["version"] for r in conn.execute("SELECT version FROM schema_migrations")}
        for version, sql in _migration_files():
            if version in done:
                continue
            with conn.transaction():
                conn.execute(sql.encode())
                conn.execute("INSERT INTO schema_migrations (version) VALUES (%s)", (version,))
            applied.append(version)
        conn.execute("SELECT pg_advisory_unlock(727301)")
    finally:
        conn.close()
    return applied


def pending_migrations(settings: Settings) -> list[str]:
    """Postgres migrations of this code that the database does not have yet. Only reads."""
    with contextlib.closing(connect(settings, autocommit=True)) as conn:
        try:
            done = {r["version"] for r in conn.execute("SELECT version FROM schema_migrations")}
        except psycopg.errors.UndefinedTable:
            done = set()
    return [version for version, _ in _migration_files() if version not in done]


def wait_for_schema(settings: Settings, interval: float = 5.0) -> None:
    """Block until the schema is at least as new as this code. For the web app, which has no
    right to migrate: until then it does not listen, so its health check fails."""
    while True:
        try:
            pending = pending_migrations(settings)
        except DB_ERROR as e:
            log.error("database not ready (%s); retrying in %.0fs", e, interval)
        else:
            if not pending:
                return
            log.error("database schema is older than this code (pending: %s); the worker or "
                      "`reeldex migrate` must apply it; retrying in %.0fs",
                      ", ".join(pending), interval)  # fmt: skip
        time.sleep(interval)
