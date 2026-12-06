"""Structured (JSON-lines) logging. Never log cookie contents or secrets."""

import gzip
import json
import logging
import logging.handlers
import os
import shutil
import sys
import time
from pathlib import Path


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        data = {
            "ts": time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(record.created)),
            "level": record.levelname,
            "logger": record.name,
            "msg": record.getMessage(),
        }
        extra = getattr(record, "ctx", None)
        if extra:
            data.update(extra)
        if record.exc_info:
            data["exc"] = self.formatException(record.exc_info)
        return json.dumps(data, ensure_ascii=False, default=str)


def _gz_namer(name: str) -> str:
    return name + ".gz"


def _gz_rotator(source: str, dest: str) -> None:
    with open(source, "rb") as f_in, gzip.open(dest, "wb") as f_out:
        shutil.copyfileobj(f_in, f_out)
    os.remove(source)


def file_handler(log_dir: Path, name: str, keep_days: int) -> logging.Handler | None:
    """Daily-rotating, gzip-compressed log file <log_dir>/<name>.log; None if unusable."""
    try:
        log_dir.mkdir(parents=True, exist_ok=True)
        h = logging.handlers.TimedRotatingFileHandler(
            log_dir / f"{name}.log", when="midnight", utc=True, backupCount=keep_days,
            encoding="utf-8",
        )  # fmt: skip
    except OSError as e:
        print(f"warning: no log file in {log_dir}: {e}", file=sys.stderr)
        return None
    h.namer = _gz_namer
    h.rotator = _gz_rotator
    # Python 3.12+ cleanup finds namer-renamed files (the .gz) by itself.
    return h


def setup_logging(
    level: str = "INFO",
    json_logs: bool = True,
    log_dir: Path | None = None,
    log_name: str | None = None,
    keep_days: int = 30,
) -> None:
    handler = logging.StreamHandler(sys.stderr)
    fmt: logging.Formatter
    if json_logs:
        fmt = JsonFormatter()
    else:
        fmt = logging.Formatter("%(asctime)s %(levelname)s %(name)s %(message)s")
    handler.setFormatter(fmt)
    handlers = [handler]
    # One file per process (log_name): processes must not share a rotating file.
    if log_dir and log_name:
        fh = file_handler(Path(log_dir), log_name, keep_days)
        if fh:
            fh.setFormatter(JsonFormatter())
            handlers.append(fh)
    root = logging.getLogger()
    root.handlers[:] = handlers
    root.setLevel(level.upper())


def log(logger: logging.Logger, level: int, msg: str, **ctx) -> None:
    """Log with structured context fields: log(logger, INFO, 'x', job=..., stage=...)."""
    logger.log(level, msg, extra={"ctx": ctx})
