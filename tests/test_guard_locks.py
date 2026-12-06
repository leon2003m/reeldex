"""Observe PostgreSQL lock contention directly, without depending on a race happening."""

import psycopg
import pytest

from reeldex import db

pytestmark = pytest.mark.pg_only


def test_transaction_lock_blocks_same_key_only_and_releases_on_rollback(conn, settings):
    other = db.connect(settings)
    try:
        db.xact_lock(conn, "guard-owner", 123)
        other.execute("SET lock_timeout = '150ms'")
        # Independent work must proceed while this transaction still holds its lock.
        db.xact_lock(other, "guard-neighbour", 123)
        db.xact_lock(other, "guard-owner", 124)
        other.commit()
        with pytest.raises(psycopg.errors.LockNotAvailable):
            db.xact_lock(other, "guard-owner", 123)
        other.rollback()
        conn.rollback()
        # Ending the holder's transaction must release the lock for the waiting caller.
        db.xact_lock(other, "guard-owner", 123)
        other.commit()
    finally:
        other.close()
        conn.rollback()
