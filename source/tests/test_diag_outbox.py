"""Error reports for CK OPS: template only, no job names, no key; queue caps."""

from __future__ import annotations

import json
import logging

import diag_outbox
from diag_outbox import DiagLogHandler, DiagOutbox, MAX_ENTRIES, event_from_record

KEY = "ckops_" + "k" * 40


def _record(msg, *args, level=logging.WARNING, exc_info=None):
    return logging.LogRecord("ckops_bridge", level, __file__, 10, msg, args, exc_info, func="scan")


def test_report_keeps_the_template_not_the_job_name():
    event = event_from_record(_record("Job %s copied to %s", "Smith Kitchen Reno", "C:\\Jobs\\Smith"), "2.6.0")
    assert event["message"] == "Job %s copied to %s"
    assert "Smith" not in json.dumps(event)
    assert event["app"] == "jobmanagerck" and event["version"] == "2.6.0" and event["level"] == "warning"
    assert len(event["request_id"]) == 32 and event["context"] == {"logger": "ckops_bridge", "func": "scan"}


def test_exception_report_has_type_and_frames_but_no_text():
    def inner():
        raise ValueError(f"bad folder Jane Testperson key {KEY}")

    try:
        inner()
    except ValueError:
        import sys
        event = event_from_record(_record("Copy failed", level=logging.ERROR, exc_info=sys.exc_info()), "2.6.0")
    text = json.dumps(event)
    assert event["error_type"] == "ValueError" and event["level"] == "error" and event["kind"] == "exception"
    assert "test_diag_outbox.inner:" in event["stack"]
    assert "Testperson" not in text and KEY not in text


def test_queue_caps_and_take(tmp_path):
    t = [0.0]
    box = DiagOutbox(str(tmp_path / "diag.jsonl"), clock=lambda: t[0])
    for i in range(MAX_ENTRIES + 7):
        box.add({"kind": "log", "message": f"m{i}"})
    assert box.count() == MAX_ENTRIES
    first = box.take(20)
    assert len(first) == 20 and first[0]["message"] == "m7"
    assert box.count() == MAX_ENTRIES - 20


def test_same_error_within_a_minute_is_queued_once(tmp_path):
    t = [0.0]
    box = DiagOutbox(str(tmp_path / "diag.jsonl"), clock=lambda: t[0])
    assert box.add({"kind": "log", "message": "x"}) is True
    assert box.add({"kind": "log", "message": "x"}) is False
    t[0] = 61.0
    assert box.add({"kind": "log", "message": "x"}) is True


def test_handler_takes_warnings_only_and_never_its_own_logger(tmp_path):
    box = DiagOutbox(str(tmp_path / "diag.jsonl"))
    handler = DiagLogHandler(box, "2.6.0")
    log = logging.getLogger("test_diag_handler")
    log.addHandler(handler)
    log.setLevel(logging.DEBUG)
    try:
        log.info("info line")
        log.warning("warn %s", "Jane Testperson")
        logging.getLogger(diag_outbox.__name__).warning("about reports")
    finally:
        log.removeHandler(handler)
    handler.handle(logging.LogRecord(diag_outbox.__name__, logging.ERROR, "", 1, "self", (), None))
    events = box.take()
    assert [e["message"] for e in events] == ["warn %s"]


def test_broken_outbox_path_never_raises(tmp_path):
    bad = tmp_path / "dir"
    bad.mkdir()
    box = DiagOutbox(str(bad))  # a folder, not a file
    handler = DiagLogHandler(box)
    handler.emit(_record("x"))
    assert box.take() == []
