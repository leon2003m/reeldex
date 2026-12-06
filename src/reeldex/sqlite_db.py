"""SQLite backend: a connection adapter that call sites use like the psycopg one.

Selection is by `database_url` scheme (see db.connect): `postgresql://...` is psycopg (unchanged),
`sqlite:///relative.db` / `sqlite:////absolute.db` is this module. This module imports nothing
from psycopg, so the core can run where psycopg is not installed.

Design, in short:

* `SqliteConnection` mirrors the slice of psycopg.Connection the code uses: `execute(sql,
  params)` returns a cursor-like object (fetchone / fetchall / fetchmany / iteration / rowcount),
  rows are plain dicts (dict_row), `commit` / `rollback` / `close`, `with conn:` (commit or
  rollback, then close, like psycopg 3), `with conn.transaction():` (savepoint), `autocommit`.
* SQL is written once, in the PG dialect, with `%s` / `%(name)s` placeholders. `translate()`
  rewrites the small, well-defined set of PG idioms that have a direct SQLite form (table below).
  Anything that does not is NOT guessed at: the call site uses `db.is_sqlite(conn)` and a
  dedicated statement (an explicit, greppable dialect switch rather than hidden magic).
* Values: uuid.UUID -> TEXT; datetime -> UTC ISO-8601 TEXT (fixed width, so it sorts and
  compares as text); Jsonb / dict -> JSON TEXT; list / tuple / set -> JSON array TEXT (used with
  `= ANY(%s)`). On the way out, the schema's declared column types ("uuid", "timestamptz",
  "jsonb", "date", "time", "boolean") drive sqlite3 converters, so rows hold UUID / aware
  datetime / parsed JSON / date / time / bool objects exactly like psycopg returns them.
  Expression columns have no declared type and come back as SQLite natives.
* Concurrency: one writer at a time. Every connection is WAL with a busy timeout; a write
  transaction starts lazily with BEGIN IMMEDIATE (before the first non-SELECT statement), so
  read-modify-write inside it is serialised and replaces advisory locks / FOR UPDATE / SKIP
  LOCKED. Plain SELECTs outside a transaction take no lock. Results are fetched eagerly, so no
  statement stays open across commit.
* LISTEN / NOTIFY has no equivalent: notifications are a no-op here and consumers rely on their
  periodic sweep.

PG idiom -> SQLite rewrite done by translate():

    %s, %(n)s, %%                      ->  ?, :n, %   (only when params are given)
    x = ANY(%s)                        ->  x IN (SELECT value FROM json_each(?))
    x <> ALL(%s)                       ->  x NOT IN (SELECT value FROM json_each(?))
    FOR UPDATE [OF t] [SKIP LOCKED]    ->  removed (BEGIN IMMEDIATE already serialises writers)
    expr::type, expr::type[]           ->  expr  (SQLite is dynamically typed)
    a +/- make_interval(secs|mins|hours|days|weeks => n)  ->  rx_add_secs(a, +/-(n * unit_s))
    :p::date - :n                      ->  date(:p, '-' || :n || ' days')
    a +/- interval 'N unit'            ->  rx_add_secs(a, +/-seconds)
    a +/- n * interval '1 unit'        ->  rx_add_secs(a, +/-(n * seconds))
    extract(epoch FROM now() - col)    ->  rx_age_s(col)  (seconds since col)
    'epoch' (a timestamp literal)      ->  '1970-01-01 00:00:00.000000+00:00'
    LIMIT :n                           ->  LIMIT coalesce(:n, -1)  (NULL = no limit, as in PG)
    GREATEST( / LEAST(                 ->  max( / min(
    ILIKE                              ->  LIKE (`like` is replaced by a Unicode-aware function)
    string_agg( / jsonb_build_object(  ->  group_concat( / json_object(
    now(), array_position(arr, x), gen_random_uuid(), make_timestamptz(...)
                                       ->  Python functions on the connection

Not translated, branched at the call site: full-text search (FTS5 tables of migrations_sqlite/
0002_search.sql, see web/queries.py), vector search (cosine in Python), `payload || jsonb`.
A result column named `payload` that comes back as text (an expression) is parsed as JSON.
    psycopg UniqueViolation            ->  UniqueViolation (raised from sqlite3.IntegrityError)
"""

import contextlib
import json
import re
import sqlite3
import threading
import uuid
from collections.abc import Iterable, Iterator
from datetime import UTC, date, datetime, time, timedelta
from functools import lru_cache
from importlib import resources
from pathlib import Path
from zoneinfo import ZoneInfo

URL_PREFIX = "sqlite:///"
_TS_FORMAT = {"sep": " ", "timespec": "microseconds"}


class UniqueViolation(Exception):  # noqa: N818 - mirrors psycopg.errors.UniqueViolation
    """A UNIQUE / PRIMARY KEY constraint failed (psycopg.errors.UniqueViolation's counterpart)."""


def path_from_url(url: str) -> str:
    """`sqlite:///rel.db` -> `rel.db`, `sqlite:////abs/x.db` -> `/abs/x.db`, `sqlite://:memory:`."""
    if url.startswith("sqlite://:memory:"):
        return ":memory:"
    if not url.startswith(URL_PREFIX):
        raise ValueError(f"not a sqlite URL: {url!r}")
    return url[len(URL_PREFIX):]


# ---- values -----------------------------------------------------------------------------------


def _fmt_ts(dt: datetime) -> str:
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC).isoformat(**_TS_FORMAT)


def _parse_ts(text: str) -> datetime:
    dt = datetime.fromisoformat(text)
    return dt if dt.tzinfo else dt.replace(tzinfo=UTC)


def _adapt(value):
    """Python value -> something sqlite3 binds."""
    if value is None or isinstance(value, (str, int, float, bytes)):  # bool is an int
        return value
    if isinstance(value, uuid.UUID):
        return str(value)
    if isinstance(value, datetime):
        return _fmt_ts(value)
    if isinstance(value, (date, time)):
        return value.isoformat()
    if hasattr(value, "obj") and type(value).__name__ in ("Jsonb", "Json"):  # psycopg wrapper
        return json.dumps(value.obj, default=str)
    if isinstance(value, dict):
        return json.dumps(value, default=str)
    if isinstance(value, (list, tuple, set, frozenset)):
        return json.dumps(list(value), default=str)
    if isinstance(value, memoryview):
        return bytes(value)
    return value


for _name, _fn in {
    "uuid": lambda b: uuid.UUID(b.decode()),
    "timestamptz": lambda b: _parse_ts(b.decode()),
    "date": lambda b: date.fromisoformat(b.decode()),
    "time": lambda b: time.fromisoformat(b.decode()),
    "jsonb": lambda b: json.loads(b),
    "boolean": lambda b: bool(int(b)),
}.items():
    sqlite3.register_converter(_name, _fn)


def _now() -> str:
    return datetime.now(UTC).isoformat(**_TS_FORMAT)


def _add_secs(ts, secs):
    if ts is None or secs is None:
        return None
    return _fmt_ts(_parse_ts(ts) + timedelta(seconds=float(secs)))


def _age_s(ts):
    if ts is None:
        return None
    return (datetime.now(UTC) - _parse_ts(ts)).total_seconds()


def _match(text, pattern):
    """PG `text ~ pattern` (regex search); NULL in, NULL out."""
    if text is None or pattern is None:
        return None
    return 1 if re.search(pattern, text) else 0


def _make_timestamptz(year, month, day, hour, minute, sec, tz="UTC"):
    """PG make_timestamptz(y, m, d, h, mi, s [, zone]) as the stored UTC text."""
    whole = int(sec)
    dt = datetime(int(year), int(month), int(day), int(hour), int(minute), whole,
                  int(round((float(sec) - whole) * 1_000_000)), tzinfo=ZoneInfo(tz))
    return _fmt_ts(dt)


@lru_cache(maxsize=256)
def _like_regex(pattern: str, escape: str | None) -> re.Pattern:
    out, i = [], 0
    while i < len(pattern):
        c = pattern[i]
        if escape and c == escape and i + 1 < len(pattern):
            i += 1
            out.append(re.escape(pattern[i]))
        elif c == "%":
            out.append(".*")
        elif c == "_":
            out.append(".")
        else:
            out.append(re.escape(c))
        i += 1
    return re.compile("".join(out), re.IGNORECASE | re.DOTALL)


def _like(pattern, text, escape=None):
    """LIKE with Unicode case folding (SQLite's own only folds ASCII); PG's ILIKE is rewritten to
    LIKE, so this is what makes `ILIKE` find 'Über' with 'über'."""
    if pattern is None or text is None:
        return None
    return 1 if _like_regex(str(pattern), escape).fullmatch(str(text)) else 0


def _array_position(arr, value):
    """PG array_position over a JSON array text: 1-based index, NULL when absent."""
    items = json.loads(arr) if arr else []
    return items.index(value) + 1 if value in items else None


# ---- SQL translation --------------------------------------------------------------------------

_PLACEHOLDER = re.compile(r"%\((\w+)\)s|%s|%%")
_ANY = re.compile(r"=\s*ANY\(\s*([?:]\w*)\s*\)", re.IGNORECASE)
_ALL = re.compile(r"(?:<>|!=)\s*ALL\(\s*([?:]\w*)\s*\)", re.IGNORECASE)
_LOCKING = re.compile(r"\bFOR\s+UPDATE(?:\s+OF\s+\w+)?(?:\s+SKIP\s+LOCKED|\s+NOWAIT)?", re.I)
_CAST = re.compile(r"::\s*[a-zA-Z_]\w*(?:\[\])?")
_MAKE_INTERVAL = re.compile(
    r"([\w.]+(?:\(\))?)\s*([+-])\s*make_interval\(\s*(secs|mins|hours|days|weeks)\s*=>\s*"
    r"([?:]\w*)\s*\)", re.IGNORECASE)
_MI_UNIT_S = {"secs": 1, "mins": 60, "hours": 3600, "days": 86400, "weeks": 604800}
_DATE_MINUS = re.compile(r"([?:]\w*)::date\s*-\s*([?:]\w*)", re.IGNORECASE)
_INTERVAL = re.compile(
    r"([\w.]+(?:\([\w.]*\))?)\s*([+-])\s*interval\s*'\s*(\d+(?:\.\d+)?)\s*"
    r"(second|minute|hour|day|week)s?\s*'", re.IGNORECASE)
_UNIT_S = {"second": 1, "minute": 60, "hour": 3600, "day": 86400, "week": 604800}
_MUL_INTERVAL = re.compile(
    r"([\w.]+(?:\(\))?)\s*([+-])\s*([?:]\w*)\s*\*\s*interval\s*'\s*1\s*"
    r"(second|minute|hour|day|week)s?\s*'", re.IGNORECASE)
_EPOCH_AGE = re.compile(
    r"extract\(\s*epoch\s+FROM\s+now\(\)\s*-\s*(coalesce\([^()]*\)|[\w.]+)\s*\)", re.IGNORECASE)
_EPOCH_LIT = re.compile(r"'epoch'")
_LIMIT = re.compile(r"\bLIMIT\s+([?:]\w*)", re.IGNORECASE)
_GREATEST = re.compile(r"\bGREATEST\(", re.IGNORECASE)
_LEAST = re.compile(r"\bLEAST\(", re.IGNORECASE)
_STRING_AGG = re.compile(r"\bstring_agg\(", re.IGNORECASE)
_ILIKE = re.compile(r"\bILIKE\b", re.IGNORECASE)
_JSON_OBJ = re.compile(r"\bjsonb_build_object\(", re.IGNORECASE)


@lru_cache(maxsize=2048)
def translate(sql: str, with_params: bool = True) -> str:
    """PG-dialect SQL -> SQLite (see the table in the module docstring)."""
    if with_params:
        def ph(m):
            if m.group(0) == "%%":
                return "%"
            return f":{m.group(1)}" if m.group(1) else "?"

        sql = _PLACEHOLDER.sub(ph, sql)
    sql = _ANY.sub(r"IN (SELECT value FROM json_each(\1))", sql)
    sql = _ALL.sub(r"NOT IN (SELECT value FROM json_each(\1))", sql)
    sql = _LOCKING.sub("", sql)
    sql = _DATE_MINUS.sub(r"date(\1, '-' || \2 || ' days')", sql)  # date - int (days)
    sql = _CAST.sub("", sql)
    def make_interval(m):
        k = _MI_UNIT_S[m[3].lower()]
        return f"rx_add_secs({m[1]}, {m[2]}({m[4]}{f' * {k}' if k != 1 else ''}))"

    sql = _MAKE_INTERVAL.sub(make_interval, sql)
    sql = _INTERVAL.sub(
        lambda m: f"rx_add_secs({m[1]}, {m[2]}{float(m[3]) * _UNIT_S[m[4].lower()]})", sql)
    sql = _MUL_INTERVAL.sub(
        lambda m: f"rx_add_secs({m[1]}, {m[2]}({m[3]} * {_UNIT_S[m[4].lower()]}))", sql)
    sql = _EPOCH_AGE.sub(r"rx_age_s(\1)", sql)
    sql = _EPOCH_LIT.sub("'1970-01-01 00:00:00.000000+00:00'", sql)
    sql = _LIMIT.sub(r"LIMIT coalesce(\1, -1)", sql)  # LIMIT NULL = no limit, as in PG
    sql = _GREATEST.sub("max(", sql)
    sql = _STRING_AGG.sub("group_concat(", sql)
    sql = _ILIKE.sub("LIKE", sql)
    sql = _JSON_OBJ.sub("json_object(", sql)
    return _LEAST.sub("min(", sql)


_WRITE_WORD = re.compile(r"\b(INSERT|UPDATE|DELETE|REPLACE)\b", re.IGNORECASE)


def _is_read(sql: str) -> bool:
    head = sql.lstrip()[:6].upper()
    if head == "WITH":  # a CTE query is a read unless it feeds a write
        return not _WRITE_WORD.search(sql)
    return head in ("SELECT", "PRAGMA", "EXPLAI")


def _dict_row(cursor: sqlite3.Cursor, row: tuple) -> dict:
    out = {d[0]: v for d, v in zip(cursor.description, row, strict=True)}
    # `payload` computed by an expression (json_set(e.payload, ...) AS payload) has no declared
    # type, so no converter ran: parse it like the column itself.
    if isinstance(out.get("payload"), str):
        out["payload"] = json.loads(out["payload"])
    return out


# ---- connection -------------------------------------------------------------------------------


class Result:
    """What `execute` returns: the cursor surface the code uses, over eagerly fetched rows."""

    def __init__(self, rows: list[dict], rowcount: int, description):
        self._rows = rows
        self._pos = 0
        self.rowcount = rowcount
        self.description = description

    def fetchone(self) -> dict | None:
        if self._pos >= len(self._rows):
            return None
        self._pos += 1
        return self._rows[self._pos - 1]

    def fetchmany(self, size: int = 1) -> list[dict]:
        out = self._rows[self._pos:self._pos + size]
        self._pos += len(out)
        return out

    def fetchall(self) -> list[dict]:
        out = self._rows[self._pos:]
        self._pos = len(self._rows)
        return out

    def __iter__(self) -> Iterator[dict]:
        return iter(self.fetchall())


class SqliteConnection:
    def __init__(self, path: str, autocommit: bool = False, timeout: float = 30.0):
        self.autocommit = autocommit
        self._sp = 0
        self._read_only = False
        self._raw =sqlite3.connect(
            path, timeout=timeout, isolation_level=None, check_same_thread=False,
            detect_types=sqlite3.PARSE_DECLTYPES,
        )
        self._raw.row_factory = _dict_row
        self._raw.create_function("now", 0, _now)
        self._raw.create_function("rx_add_secs", 2, _add_secs, deterministic=True)
        self._raw.create_function("gen_random_uuid", 0, lambda: str(uuid.uuid4()))
        self._raw.create_function("rx_age_s", 1, _age_s)
        self._raw.create_function("rx_match", 2, _match, deterministic=True)
        self._raw.create_function("array_position", 2, _array_position, deterministic=True)
        self._raw.create_function("make_timestamptz", 6, _make_timestamptz, deterministic=True)
        self._raw.create_function("make_timestamptz", 7, _make_timestamptz, deterministic=True)
        self._raw.create_function("like", 2, _like, deterministic=True)
        self._raw.create_function("like", 3, _like, deterministic=True)
        self._raw.execute("PRAGMA foreign_keys = ON")
        if path != ":memory:":
            self._raw.execute("PRAGMA journal_mode = WAL")
            self._raw.execute("PRAGMA synchronous = NORMAL")

    @property
    def read_only(self) -> bool:
        return self._read_only

    @read_only.setter
    def read_only(self, value: bool) -> None:
        """psycopg's `conn.read_only`: refuse writes (PRAGMA query_only) until reset."""
        self._read_only = bool(value)
        self._raw.execute(f"PRAGMA query_only = {int(self._read_only)}")

    @property
    def closed(self) -> bool:
        try:
            self._raw.total_changes  # noqa: B018 - raises once closed
        except sqlite3.ProgrammingError:
            return True
        return False

    @property
    def in_transaction(self) -> bool:
        return self._raw.in_transaction

    def _begin(self) -> None:
        if not self._raw.in_transaction and not self._read_only:  # (read-only: writes fail anyway)
            self._raw.execute("BEGIN IMMEDIATE")

    def begin_write(self) -> None:
        """Take the write lock now (what a PG advisory transaction lock is used for)."""
        if not self.autocommit:
            self._begin()

    def execute(self, sql: str | bytes, params=None) -> Result:
        if isinstance(sql, bytes):
            sql = sql.decode()
        text = translate(sql, params is not None)
        if params is None:
            bound: dict | tuple = ()
        elif isinstance(params, dict):
            bound = {k: _adapt(v) for k, v in params.items()}
        else:
            bound = tuple(_adapt(v) for v in params)
        if not self.autocommit and not _is_read(text):
            self._begin()
        try:
            cur = self._raw.execute(text, bound)
        except sqlite3.IntegrityError as e:
            if str(e).startswith(("UNIQUE constraint failed", "PRIMARY KEY")):
                raise UniqueViolation(str(e)) from e
            raise
        rows = cur.fetchall() if cur.description else []
        return Result(rows, cur.rowcount, cur.description)

    def executemany(self, sql: str, seq: Iterable) -> None:
        for params in seq:
            self.execute(sql, params)

    def commit(self) -> None:
        if self._raw.in_transaction:
            self._raw.execute("COMMIT")

    def rollback(self) -> None:
        if self._raw.in_transaction:
            self._raw.execute("ROLLBACK")

    def close(self) -> None:
        if not self.closed:
            self._raw.close()

    @contextlib.contextmanager
    def transaction(self):
        """psycopg's `conn.transaction()`: a savepoint inside the connection's open transaction
        (non-autocommit mode starts it here, as psycopg's implicit one would have), a real
        transaction in autocommit mode."""
        real = self.autocommit and not self._raw.in_transaction
        if real:
            self._raw.execute("BEGIN IMMEDIATE")
        elif not self._raw.in_transaction:
            self._begin()
        self._sp += 1
        name = f"rx_sp{self._sp}"
        self._raw.execute(f"SAVEPOINT {name}")
        try:
            yield self
        except BaseException:
            self._raw.execute(f"ROLLBACK TO {name}")
            self._raw.execute(f"RELEASE {name}")
            if real:
                self._raw.execute("ROLLBACK")
            raise
        else:
            self._raw.execute(f"RELEASE {name}")
            if real:
                self._raw.execute("COMMIT")

    def __enter__(self) -> SqliteConnection:
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        try:
            if exc_type is None:
                self.commit()
            else:
                self.rollback()
        finally:
            self.close()


def connect(url: str, autocommit: bool = False) -> SqliteConnection:
    path = path_from_url(url)
    if path != ":memory:":
        Path(path).parent.mkdir(parents=True, exist_ok=True)
    return SqliteConnection(path, autocommit=autocommit)


class PoolTimeout(Exception):  # noqa: N818 - mirrors psycopg_pool.PoolTimeout
    """No connection became available in time (SqlitePool opens on demand, never raises it)."""


class SqlitePool:
    """The slice of psycopg_pool.ConnectionPool the web app uses (getconn / putconn / close).
    SQLite connections are cheap: idle ones are kept up to `max_size`, extra ones are opened on
    demand and closed on return."""

    def __init__(self, url: str, max_size: int = 10):
        self.url = url
        self.max_size = max_size
        self._idle: list[SqliteConnection] = []
        self._lock = threading.Lock()

    def getconn(self) -> SqliteConnection:
        with self._lock:
            while self._idle:
                conn = self._idle.pop()
                if not conn.closed:
                    return conn
        return connect(self.url)

    def putconn(self, conn: SqliteConnection) -> None:
        try:
            conn.rollback()
            conn.read_only = False
        except sqlite3.Error:
            conn.close()
            return
        with self._lock:
            if not conn.closed and len(self._idle) < self.max_size:
                self._idle.append(conn)
                return
        conn.close()

    def close(self) -> None:
        with self._lock:
            idle, self._idle = self._idle, []
        for conn in idle:
            conn.close()


# ---- migrations -------------------------------------------------------------------------------


def migration_files() -> list[tuple[str, str]]:
    root = resources.files("reeldex") / "migrations_sqlite"
    files = sorted((p for p in root.iterdir() if p.name.endswith(".sql")), key=lambda p: p.name)
    return [(p.name.removesuffix(".sql"), p.read_text(encoding="utf-8")) for p in files]


def split_statements(script: str) -> list[str]:
    """Split a SQL script into statements (trigger bodies included) with the sqlite3 parser."""
    out, buf = [], ""
    for line in script.splitlines(keepends=True):
        buf += line
        if sqlite3.complete_statement(buf):
            if buf.strip().strip(";").strip() and not all(
                ln.strip().startswith("--") or not ln.strip() for ln in buf.splitlines()
            ):
                out.append(buf.strip())
            buf = ""
    return out


def migrate(url: str) -> list[str]:
    """Apply pending numbered migrations from migrations_sqlite/, all in one write transaction
    (BEGIN IMMEDIATE is the lock; DDL is transactional in SQLite). Idempotent."""
    applied: list[str] = []
    conn = connect(url, autocommit=True)
    try:
        conn._raw.execute("BEGIN IMMEDIATE")  # noqa: SLF001
        try:
            conn.execute(
                "CREATE TABLE IF NOT EXISTS schema_migrations ("
                "version text PRIMARY KEY, "
                "applied_at timestamptz TEXT NOT NULL "
                "DEFAULT (strftime('%Y-%m-%d %H:%M:%f+00:00', 'now')))"
            )
            done = {r["version"] for r in conn.execute("SELECT version FROM schema_migrations")}
            for version, sql in migration_files():
                if version in done:
                    continue
                for stmt in split_statements(sql):
                    conn.execute(stmt)
                conn.execute("INSERT INTO schema_migrations (version) VALUES (%s)", (version,))
                applied.append(version)
            conn._raw.execute("COMMIT")  # noqa: SLF001
        except BaseException:
            conn.rollback()
            raise
    finally:
        conn.close()
    return applied
