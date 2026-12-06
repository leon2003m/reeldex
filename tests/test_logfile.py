"""Optional per-process log file: daily rotation, gzip, retention."""

import gzip
import logging
import os

import pytest

from reeldex import logging_setup
from reeldex.logging_setup import file_handler, setup_logging

pytestmark = pytest.mark.portable


@pytest.fixture(autouse=True)
def _restore_root():
    root = logging.getLogger()
    old, lvl = root.handlers[:], root.level
    yield
    for h in root.handlers:
        if h not in old:
            h.close()
    root.handlers[:] = old
    root.setLevel(lvl)


def _file_handlers():
    return [h for h in logging.getLogger().handlers if isinstance(h, logging.FileHandler)]


def test_writes_json_lines_to_own_file(tmp_path):
    setup_logging("INFO", True, tmp_path, "worker", 30)
    logging.getLogger("x").info("hello")
    for h in _file_handlers():
        h.flush()
    text = (tmp_path / "worker.log").read_text()
    assert '"msg": "hello"' in text and '"level": "INFO"' in text


def test_no_file_handler_when_unset(tmp_path):
    setup_logging("INFO", True, None, "worker", 30)
    assert _file_handlers() == []
    setup_logging("INFO", True, tmp_path, None, 30)  # e.g. the show command: no name
    assert _file_handlers() == []
    assert list(tmp_path.iterdir()) == []


def test_rotation_compresses(tmp_path):
    h = file_handler(tmp_path, "web", 30)
    h.setFormatter(logging_setup.JsonFormatter())
    lg = logging.getLogger("rot")
    lg.propagate = False
    lg.addHandler(h)
    lg.warning("before rotation")
    h.doRollover()
    lg.warning("after rotation")
    h.close()
    gz = [p for p in tmp_path.iterdir() if p.name.endswith(".gz")]
    assert len(gz) == 1 and gz[0].name.startswith("web.log.")
    assert "before rotation" in gzip.open(gz[0], "rt").read()
    assert "after rotation" in (tmp_path / "web.log").read_text()


def test_retention_deletes_old_gz(tmp_path):
    old = [f"2020-01-0{i}" for i in range(1, 6)]
    for d in old:
        (tmp_path / f"web.log.{d}.gz").write_bytes(gzip.compress(b"x\n"))
    h = file_handler(tmp_path, "web", 2)
    lg = logging.getLogger("ret")
    lg.propagate = False
    lg.addHandler(h)
    lg.warning("a")
    h.doRollover()  # creates today's .gz and then prunes to the newest 2
    h.close()
    left = sorted(p.name for p in tmp_path.iterdir() if p.name.endswith(".gz"))
    assert len(left) == 2
    assert "web.log.2020-01-01.gz" not in left


def test_unwritable_dir_does_not_crash(tmp_path, capsys):
    blocker = tmp_path / "file"
    blocker.write_text("x")
    setup_logging("INFO", True, blocker / "sub", "worker", 30)  # mkdir under a file fails
    logging.getLogger("x").info("still works")
    assert _file_handlers() == []
    assert "no log file" in capsys.readouterr().err
    if os.geteuid() != 0:
        ro = tmp_path / "ro"
        ro.mkdir(mode=0o500)
        assert file_handler(ro, "worker", 30) is None
