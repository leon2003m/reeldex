"""Shared plumbing of the two read-only evaluation commands (`ask-eval`, `extract-eval`).

They measure prompts on the real library and write only into their own `--out` directory: the
database is opened read-only (and proven to be, see `open_readonly`), nothing is queued, stored
or notified. LLM calls are plain `llm.chat` calls with the app's settings.
"""

import hashlib
import json
import subprocess
from datetime import UTC, datetime
from pathlib import Path

from . import db
from .config import Settings


class NotReadOnly(RuntimeError):
    """The database connection would accept writes: an eval run must never go on."""


def open_readonly(settings: Settings):
    """A connection that refuses writes. The flag is set like the web app does, then probed with a
    real write attempt, so a connection that ignores the flag fails here and not after a write."""
    conn = db.connect(settings)
    conn.read_only = True
    try:
        conn.execute("CREATE TEMP TABLE _reeldex_eval_probe (x integer)")
    except Exception:  # noqa: BLE001  (any refusal is the expected answer)
        conn.rollback()
        return conn
    conn.rollback()
    conn.close()
    raise NotReadOnly("database connection is not read-only; refusing to run")


def utc_stamp() -> str:
    return datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")


def now_iso() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def sha256_file(path: Path) -> str:
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def git_commit() -> str | None:
    """HEAD of the checkout this code runs from (None outside a git checkout)."""
    try:
        r = subprocess.run(["git", "rev-parse", "HEAD"], cwd=Path(__file__).parent,
                           capture_output=True, text=True, timeout=5, check=True)
        return r.stdout.strip() or None
    except (OSError, subprocess.SubprocessError):
        return None


def out_dir(arg: str | None, kind: str) -> Path:
    d = Path(arg) if arg else Path("var/eval/runs") / f"{kind}-{utc_stamp()}"
    d.mkdir(parents=True, exist_ok=True)
    return d


def write_json(path: Path, obj) -> None:
    path.write_text(json.dumps(obj, ensure_ascii=False, indent=2, default=str) + "\n")


def read_jsonl(path: Path) -> list[dict]:
    return [json.loads(ln) for ln in Path(path).read_text().splitlines() if ln.strip()]


def md_cell(text) -> str:
    return str(text).replace("|", "\\|").replace("\n", " ")
