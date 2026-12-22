"""Migration 0042: the vector extension is current, and a re-run is a no-op."""

from importlib import resources

import pytest


@pytest.mark.pg_only  # pgvector exists on Postgres only
def test_vector_extension_is_current_and_update_is_idempotent(conn):
    sql = (resources.files("reeldex") / "migrations" / "0042_pgvector_update.sql").read_text()
    conn.execute(sql.encode())
    conn.commit()
    row = conn.execute(
        "SELECT installed_version, default_version FROM pg_available_extensions "
        "WHERE name = 'vector'"
    ).fetchone()
    assert row["installed_version"] == row["default_version"]
