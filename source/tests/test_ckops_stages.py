"""Tests for source/ckops_stages.py."""

from __future__ import annotations

import json
import os
import threading

import pytest

import ckops_stages
from ckops_stages import StageRecord


@pytest.fixture()
def path(tmp_path):
    return str(tmp_path / "ckops_stages.json")


def test_new_record_creates_no_file(path):
    record = StageRecord(path)
    assert record.has("a/b", "files_ready") is False
    assert not os.path.exists(path)


def test_mark_then_has(path):
    record = StageRecord(path)
    assert record.mark("a/b", "files_ready") is True
    assert record.has("a/b", "files_ready") is True
    assert record.has("a/b", "labels_printed") is False
    assert record.has("a/c", "files_ready") is False


def test_mark_twice_returns_false(path):
    record = StageRecord(path)
    assert record.mark("a/b", "files_ready") is True
    assert record.mark("a/b", "files_ready") is False
    with open(path, encoding="utf-8") as fh:
        assert json.load(fh) == {"a/b": ["files_ready"]}


def test_persists_across_instances(path):
    StageRecord(path).mark("a/b", "files_ready")
    StageRecord(path).mark("a/b", "files_on_usb")
    reloaded = StageRecord(path)
    assert reloaded.has("a/b", "files_ready")
    assert reloaded.has("a/b", "files_on_usb")
    with open(path, encoding="utf-8") as fh:
        assert json.load(fh) == {"a/b": ["files_ready", "files_on_usb"]}


def test_no_temp_file_left(path, tmp_path):
    StageRecord(path).mark("a/b", "files_ready")
    assert sorted(os.listdir(tmp_path)) == ["ckops_stages.json"]


def test_creates_missing_directory(tmp_path):
    nested = str(tmp_path / "x" / "y" / "ckops_stages.json")
    StageRecord(nested).mark("a/b", "files_ready")
    assert os.path.exists(nested)


@pytest.mark.parametrize("content", ["{not json", "[1, 2]", ""])
def test_corrupt_file_starts_empty_and_is_moved_aside(path, content, caplog):
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(content)
    record = StageRecord(path)
    assert record.has("a/b", "files_ready") is False
    assert os.path.exists(path + ".corrupt")
    assert "starting empty" in caplog.text
    record.mark("a/b", "files_ready")
    assert StageRecord(path).has("a/b", "files_ready")


def test_skips_malformed_entries(path):
    with open(path, "w", encoding="utf-8") as fh:
        json.dump({"a/b": ["files_ready", 3], "c/d": "bad"}, fh)
    record = StageRecord(path)
    assert record.has("a/b", "files_ready")
    assert not record.has("c/d", "bad")


def test_write_error_rolls_back(path, monkeypatch):
    record = StageRecord(path)

    def boom(*_args, **_kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(ckops_stages, "atomic_write_text", boom)
    with pytest.raises(OSError):
        record.mark("a/b", "files_ready")
    assert record.has("a/b", "files_ready") is False


def test_concurrent_marks_are_consistent(path):
    record = StageRecord(path)
    refs = [f"job/{i}" for i in range(40)]

    def worker(chunk):
        for ref in chunk:
            record.mark(ref, "files_ready")

    threads = [threading.Thread(target=worker, args=(refs[i::4],))
               for i in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    reloaded = StageRecord(path)
    assert all(reloaded.has(ref, "files_ready") for ref in refs)


def test_default_path_is_under_user_jobmanager_dir():
    assert ckops_stages.STAGES_PATH.endswith(
        os.path.join(".jobmanager", "ckops_stages.json")
    )
