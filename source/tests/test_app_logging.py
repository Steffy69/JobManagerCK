"""app_logging: JSON lines file, uncaught errors logged and reported, crash trace file."""

from __future__ import annotations

import json
import logging
import sys
import threading

import pytest

import app_logging
import diag_outbox


@pytest.fixture
def logging_setup(tmp_path, monkeypatch):
    root = logging.getLogger()
    old_handlers, old_level = list(root.handlers), root.level
    monkeypatch.setattr(sys, "excepthook", lambda *a: None)
    monkeypatch.setattr(threading, "excepthook", threading.excepthook)
    box = diag_outbox.DiagOutbox(str(tmp_path / "diag.jsonl"))
    app_logging.setup_logging(version="2.6.0", log_dir=str(tmp_path / "logs"), outbox=box)
    yield tmp_path / "logs", box
    for handler in root.handlers[:]:
        if handler not in old_handlers:
            root.removeHandler(handler)
            handler.close()
    root.setLevel(old_level)
    import faulthandler
    faulthandler.disable()
    diag_outbox.set_default_outbox(None)


def _lines(log_dir):
    return [json.loads(x) for x in (log_dir / "jobmanager.jsonl").read_text(encoding="utf-8").splitlines()]


def test_log_lines_are_json(logging_setup):
    log_dir, _ = logging_setup
    logging.getLogger("x").info("hello %s", "there")
    line = _lines(log_dir)[-1]
    assert line["msg"] == "hello there" and line["level"] == "INFO" and line["logger"] == "x"


def test_uncaught_main_thread_error_is_logged_and_reported(logging_setup):
    log_dir, box = logging_setup
    try:
        raise RuntimeError("boom in a slot")
    except RuntimeError:
        sys.excepthook(*sys.exc_info())
    line = _lines(log_dir)[-1]
    assert line["level"] == "CRITICAL" and line["exc_type"] == "RuntimeError"
    events = box.take()
    assert events[-1]["error_type"] == "RuntimeError" and events[-1]["message"] == "Uncaught error in %s"


def test_uncaught_thread_error_is_logged(logging_setup):
    log_dir, box = logging_setup

    def work():
        raise KeyError("nope")

    t = threading.Thread(target=work, name="worker-1")
    t.start()
    t.join()
    assert any(x.get("exc_type") == "KeyError" for x in _lines(log_dir))
    assert box.take()[-1]["error_type"] == "KeyError"


def test_crash_trace_file_is_open(logging_setup):
    import faulthandler

    log_dir, _ = logging_setup
    assert faulthandler.is_enabled() and (log_dir / "faults.log").exists()
