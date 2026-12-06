"""Portability guard: every table and column of the Postgres schema must exist in the SQLite
schema (src/reeldex/migrations_sqlite). A new PG migration that adds a table or column fails this
test until the SQLite migration set gets the matching change.

Runs whatever REELDEX_TEST_DB says: it builds its own throwaway PG database and SQLite file."""

import psycopg
import pytest

from reeldex import db, sqlite_db
from reeldex.config import Settings

IGNORED_TABLES = {"schema_migrations"}  # each backend keeps its own copy


def _pg_columns(url: str) -> dict[str, set[str]]:
    with psycopg.connect(url) as c:
        rows = c.execute(
            "SELECT table_name, column_name FROM information_schema.columns "
            "WHERE table_schema = 'public'"
        ).fetchall()
    out: dict[str, set[str]] = {}
    for table, column in rows:
        out.setdefault(table, set()).add(column)
    return {t: cols for t, cols in out.items() if t not in IGNORED_TABLES}


def _sqlite_columns(url: str) -> dict[str, set[str]]:
    conn = sqlite_db.connect(url)
    try:
        tables = [
            r["name"] for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%' "
                "AND name NOT LIKE 'fts\\_%' ESCAPE '\\'")  # FTS5 tables: SQLite-only search index
        ]
        out = {t: {r["name"] for r in conn.execute(f"PRAGMA table_info({t})")} for t in tables}
    finally:
        conn.close()
    return {t: cols for t, cols in out.items() if t not in IGNORED_TABLES}


@pytest.fixture(scope="module")
def sqlite_url(tmp_path_factory):
    url = f"sqlite:///{tmp_path_factory.mktemp('parity') / 'schema.db'}"
    db.migrate(Settings(_env_file=None, database_url=url))
    return url


def test_every_pg_table_and_column_exists_in_sqlite(pg_db_url, sqlite_url):
    pg, lite = _pg_columns(pg_db_url), _sqlite_columns(sqlite_url)
    missing_tables = sorted(set(pg) - set(lite))
    assert not missing_tables, f"tables missing in migrations_sqlite: {missing_tables}"
    missing_columns = {
        f"{t}.{c}": None for t in pg for c in sorted(pg[t] - lite[t])
    }
    assert not missing_columns, f"columns missing in migrations_sqlite: {sorted(missing_columns)}"


def test_sqlite_has_no_table_or_column_unknown_to_pg(pg_db_url, sqlite_url):
    """The other direction: a typo or a leftover would otherwise go unnoticed."""
    pg, lite = _pg_columns(pg_db_url), _sqlite_columns(sqlite_url)
    assert sorted(set(lite) - set(pg)) == []
    assert {t: sorted(lite[t] - pg[t]) for t in lite if lite[t] - pg[t]} == {}


def test_sqlite_migrate_is_idempotent(sqlite_url):
    assert db.migrate(Settings(_env_file=None, database_url=sqlite_url)) == []
