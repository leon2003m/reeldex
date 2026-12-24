"""Least-privilege roles (deploy/postgres/roles.sh), the password file and the web's schema wait."""

import os
import shutil
import subprocess
import uuid
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

import psycopg
import pytest

from reeldex import aiexport, db
from reeldex.config import Settings

SCRIPT = Path(__file__).resolve().parents[1] / "deploy/postgres/roles.sh"


def test_password_file_replaces_the_url_password(tmp_path):
    f = tmp_path / "pw"
    f.write_text("p@ss:/w?rd#%\n")
    s = Settings(_env_file=None, database_url="postgresql://reeldex_web:old@db:5432/reeldex",
                 database_password_file=f)  # fmt: skip
    assert s.database_url == "postgresql://reeldex_web:p%40ss%3A%2Fw%3Frd%23%25@db:5432/reeldex"
    s = Settings(_env_file=None, database_url="postgresql://u@db/x", database_password_file=f)
    assert urlsplit(s.database_url).hostname == "db"


def test_password_file_errors(tmp_path):
    f = tmp_path / "pw"
    f.write_text("\n")
    with pytest.raises(ValueError, match="empty"):
        Settings(_env_file=None, database_password_file=f)
    f.write_text("secret-value")
    with pytest.raises(ValueError, match="user name") as e:
        Settings(_env_file=None, database_url="postgresql://db/x", database_password_file=f)
    assert "secret-value" not in str(e.value)


@pytest.fixture
def role_db(tmp_path):
    """An empty database with the role setup applied, as on a fresh cluster. Needs psql and a
    superuser URL (CI has both); the role names are unique because roles are cluster-wide."""
    base = Settings()
    if db.is_sqlite_url(base.database_url) or shutil.which("psql") is None:
        pytest.skip("needs Postgres and psql")
    try:
        admin = psycopg.connect(base.database_url, autocommit=True, connect_timeout=3)
    except psycopg.OperationalError as e:
        pytest.skip(f"dev Postgres not reachable: {e}")
    prefix = f"rxt{uuid.uuid4().hex[:8]}"
    parts = urlsplit(base.database_url)
    admin.execute(f'CREATE DATABASE "{prefix}"')
    for name in ("app", "web", "export"):
        (tmp_path / f"pg_{name}_password").write_text(f"pw-{name}'\"\\ $x\n")
    env = dict(os.environ, PGHOST=parts.hostname, PGPORT=str(parts.port or 5432),
               PGUSER=parts.username, PGPASSWORD=parts.password or "", PGDATABASE=prefix,
               REELDEX_SECRETS=str(tmp_path), REELDEX_ROLE_PREFIX=prefix)  # fmt: skip

    def apply():
        subprocess.run(["sh", str(SCRIPT)], env=env, check=True, capture_output=True)

    def settings(role):
        netloc = f"{prefix}_{role}@{parts.hostname}:{parts.port or 5432}"
        url = urlunsplit(parts._replace(netloc=netloc, path=f"/{prefix}"))
        return Settings(_env_file=None, database_url=url,
                        database_password_file=tmp_path / f"pg_{role}_password")  # fmt: skip

    try:
        apply()
        yield settings, apply
    finally:
        admin.execute(f'DROP DATABASE IF EXISTS "{prefix}" WITH (FORCE)')
        for name in ("app", "web", "export"):
            admin.execute(f'DROP ROLE IF EXISTS "{prefix}_{name}"')
        admin.close()


def denied(settings, sql, error=psycopg.errors.InsufficientPrivilege):
    with db.connect(settings, autocommit=True) as conn, pytest.raises(error):
        conn.execute(sql)


@pytest.mark.pg_only
def test_roles_on_a_fresh_database(role_db):
    settings, apply = role_db
    web, app, export = settings("web"), settings("app"), settings("export")
    assert db.pending_migrations(web)  # the web app would wait
    assert db.migrate(app)  # every migration runs without a superuser
    assert db.pending_migrations(web) == []
    apply()  # idempotent

    uid = uuid.uuid4()
    with db.connect(web) as conn:
        conn.execute("INSERT INTO users (id, name) VALUES (%s, 'a')", (uid,))
        conn.execute("UPDATE users SET language = 'de' WHERE id = %s", (uid,))
    denied(web, "CREATE TABLE nope (x int)")
    denied(web, "DELETE FROM schema_migrations")
    denied(web, "TRUNCATE users CASCADE")
    denied(web, "ALTER TABLE users ADD COLUMN nope int")

    with db.connect(export) as conn:  # everything the export reads is granted
        assert conn.execute("SELECT 1 FROM users WHERE id = %s", (uid,)).fetchone()
    denied(export, "INSERT INTO users (id, name) VALUES (gen_random_uuid(), 'b')",
           psycopg.errors.ReadOnlySqlTransaction)  # fmt: skip
    with db.connect(export, autocommit=True) as conn:  # the setting is a default, not the guard
        conn.execute("SET default_transaction_read_only = off")
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            conn.execute("INSERT INTO users (id, name) VALUES (gen_random_uuid(), 'b')")
    denied(export, "SELECT * FROM jobs")
    denied(export, "SELECT * FROM user_identities")

    with db.connect(app) as conn:  # a later migration's table
        conn.execute("CREATE TABLE later (id bigserial PRIMARY KEY, x int)")
    with db.connect(web) as conn:
        conn.execute("INSERT INTO later (x) VALUES (1)")
        assert conn.execute("SELECT x FROM later").fetchone()["x"] == 1
    denied(export, "SELECT * FROM later")


@pytest.mark.pg_only
def test_export_role_renders_an_export(role_db):
    settings, _ = role_db
    app = settings("app")
    db.migrate(app)
    uid, sid = uuid.uuid4(), uuid.uuid4()
    with db.connect(app) as conn:
        conn.execute("INSERT INTO users (id, name) VALUES (%s, 'a')", (uid,))
        conn.execute(
            "INSERT INTO sources (id, user_id, source_key, url, platform, summary) "
            "VALUES (%s, %s, 'k', 'https://example.org/v', 'youtube', 'A summary')", (sid, uid))
        eid = uuid.uuid4()
        conn.execute("INSERT INTO entries (id, user_id, type, natural_key) "
                     "VALUES (%s, %s, 'idea', 'k')", (eid, uid))  # fmt: skip
        conn.execute("INSERT INTO evidence (id, user_id, entry_id, source_id) "
                     "VALUES (%s, %s, %s, %s)", (uuid.uuid4(), uid, eid, sid))  # fmt: skip
        ref = conn.execute("SELECT ref FROM sources").fetchone()["ref"]
    with db.connect(settings("export")) as conn:
        conn.read_only = True
        assert "A summary" in aiexport.render_for_user(conn, uid, [ref])


@pytest.mark.pg_only
def test_web_waits_until_the_schema_is_current(settings, monkeypatch, caplog):
    states = iter([["0001_init"], []])
    monkeypatch.setattr(db, "pending_migrations", lambda s: next(states))
    monkeypatch.setattr(db.time, "sleep", lambda s: None)
    db.wait_for_schema(settings)
    assert "older than this code (pending: 0001_init)" in caplog.text
    monkeypatch.undo()
    assert db.pending_migrations(settings) == []
