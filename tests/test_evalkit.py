"""Small helpers shared by the eval runners."""

import json
import subprocess
from pathlib import Path

import pytest

from reeldex import evalkit


def test_sha256_text_and_file_agree(tmp_path):
    p = tmp_path / "f.txt"
    p.write_text("héllo")
    assert evalkit.sha256_text("héllo") == evalkit.sha256_file(p)
    assert len(evalkit.sha256_text("")) == 64


def test_stamps_have_the_expected_shape():
    assert len(evalkit.utc_stamp()) == 16 and evalkit.utc_stamp().endswith("Z")
    assert evalkit.now_iso().endswith("+00:00")


def test_out_dir_uses_arg_or_kind_stamp(tmp_path, monkeypatch):
    d = evalkit.out_dir(str(tmp_path / "a" / "b"), "ask")
    assert d.is_dir() and d.name == "b"
    monkeypatch.chdir(tmp_path)
    d2 = evalkit.out_dir(None, "extract")
    assert d2.is_dir() and d2.name.startswith("extract-")
    assert d2.parent.as_posix() == "var/eval/runs"


def test_write_json_and_read_jsonl_roundtrip(tmp_path):
    p = tmp_path / "x.json"
    evalkit.write_json(p, {"é": 1, "p": Path("/a")})
    assert p.read_text().endswith("\n")
    assert json.loads(p.read_text()) == {"é": 1, "p": "/a"}  # default=str
    assert "é" in p.read_text()  # not ascii-escaped

    j = tmp_path / "r.jsonl"
    j.write_text('{"a": 1}\n\n   \n{"b": 2}\n')
    assert evalkit.read_jsonl(j) == [{"a": 1}, {"b": 2}]


def test_read_jsonl_bad_line_raises(tmp_path):
    j = tmp_path / "r.jsonl"
    j.write_text('{"a": 1}\nnot json\n')
    with pytest.raises(json.JSONDecodeError):
        evalkit.read_jsonl(j)


def test_md_cell_escapes_table_breakers():
    assert evalkit.md_cell("a|b\nc") == "a\\|b c"
    assert evalkit.md_cell(None) == "None"
    assert evalkit.md_cell(5) == "5"


def test_git_commit_none_when_git_missing_or_silent(monkeypatch):
    def boom(*a, **k):
        raise FileNotFoundError("git")

    monkeypatch.setattr(subprocess, "run", boom)
    assert evalkit.git_commit() is None
    monkeypatch.setattr(subprocess, "run",
                        lambda *a, **k: subprocess.CompletedProcess(a, 0, " \n", ""))
    assert evalkit.git_commit() is None
