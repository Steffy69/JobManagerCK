"""Tests for source/ckops_outbox.py."""

from __future__ import annotations

import json
import logging
import os

import pytest

import ckops_outbox
from ckops_events import build_event
from ckops_outbox import Outbox, OutboxFull


@pytest.fixture()
def paths(tmp_path):
    return {
        "path": str(tmp_path / "ckops_outbox.jsonl"),
        "parked_path": str(tmp_path / "ckops_parked.jsonl"),
        "corrupt_path": str(tmp_path / "ckops_outbox.corrupt.jsonl"),
    }


@pytest.fixture()
def outbox(paths):
    return Outbox(**paths)


def _event(n: int, stage: str = "labels_printed") -> dict:
    return build_event(stage, f"jobs/job-{n}", f"Job {n}",
                       occurred_at="2026-12-12T08:00:00+10:00")


def _ids(events):
    return [e["event_id"] for e in events]


def test_new_outbox_creates_no_files(outbox, tmp_path):
    assert outbox.count() == 0
    assert outbox.pending() == []
    assert outbox.parked_count() == 0
    assert os.listdir(tmp_path) == []


def test_append_and_pending_fifo(outbox):
    events = [_event(i) for i in range(5)]
    for e in events:
        assert outbox.append(e) is True
    assert outbox.count() == 5
    assert _ids(outbox.pending()) == _ids(events)
    assert _ids(outbox.pending(limit=2)) == _ids(events[:2])
    assert outbox.pending(limit=0) == []


def test_append_duplicate_id_is_skipped(outbox):
    e = _event(1)
    assert outbox.append(e) is True
    assert outbox.append(dict(e)) is False
    assert outbox.count() == 1


def test_append_invalid_raises(outbox):
    bad = {**_event(1), "stage": "bogus"}
    with pytest.raises(ValueError):
        outbox.append(bad)
    assert outbox.count() == 0


def test_pending_returns_copies(outbox):
    outbox.append(_event(1))
    first = outbox.pending()
    first[0]["job_name"] = "changed"
    assert outbox.pending()[0]["job_name"] == "Job 1"


def test_append_does_not_keep_caller_object(outbox):
    e = _event(1)
    outbox.append(e)
    e["job_name"] = "changed"
    assert outbox.pending()[0]["job_name"] == "Job 1"


def test_persists_across_instances(paths):
    first = Outbox(**paths)
    events = [_event(i) for i in range(3)]
    for e in events:
        first.append(e)
    assert _ids(Outbox(**paths).pending()) == _ids(events)


def test_remove(outbox, paths):
    events = [_event(i) for i in range(4)]
    for e in events:
        outbox.append(e)
    assert outbox.remove([events[1]["event_id"], "unknown"]) == 1
    assert outbox.remove([]) == 0
    expected = _ids([events[0], events[2], events[3]])
    assert _ids(outbox.pending()) == expected
    assert _ids(Outbox(**paths).pending()) == expected


def test_remove_all_leaves_empty_file(outbox, paths):
    e = _event(1)
    outbox.append(e)
    outbox.remove([e["event_id"]])
    assert outbox.count() == 0
    assert Outbox(**paths).count() == 0
    assert not os.path.exists(paths["path"] + ".tmp")


def test_park_moves_events_with_reason(outbox, paths):
    events = [_event(i) for i in range(3)]
    for e in events:
        outbox.append(e)
    assert outbox.parked_count() == 0
    assert outbox.park([events[0]["event_id"]], "rejected: unknown job") == 1
    assert outbox.park(["unknown"], "x") == 0
    assert _ids(outbox.pending()) == _ids(events[1:])
    assert outbox.parked_count() == 1
    with open(paths["parked_path"], encoding="utf-8") as fh:
        lines = [json.loads(line) for line in fh if line.strip()]
    assert len(lines) == 1
    assert lines[0]["event"] == events[0]
    assert lines[0]["reason"] == "rejected: unknown job"
    assert lines[0]["parked_at"]
    assert Outbox(**paths).parked_count() == 1


def test_corrupt_lines_are_quarantined(paths, caplog):
    good = [_event(1), _event(2)]
    with open(paths["path"], "w", encoding="utf-8") as fh:
        fh.write(json.dumps(good[0]) + "\n")
        fh.write("{not json\n")
        fh.write(json.dumps({"event_id": "x"}) + "\n")
        fh.write("\n")
        fh.write(json.dumps(good[1]) + "\n")
    with caplog.at_level(logging.WARNING):
        outbox = Outbox(**paths)
        assert _ids(outbox.pending()) == _ids(good)
    assert "2 bad line(s)" in caplog.text
    with open(paths["corrupt_path"], encoding="utf-8") as fh:
        corrupt = [line for line in fh if line.strip()]
    assert len(corrupt) == 2
    # Outbox file was compacted: a fresh load finds no bad lines.
    caplog.clear()
    assert Outbox(**paths).count() == 2
    assert "bad line" not in caplog.text


def test_torn_last_line_does_not_eat_next_append(paths):
    first = _event(1)
    with open(paths["path"], "w", encoding="utf-8") as fh:
        fh.write(json.dumps(first) + "\n")
        fh.write('{"event_id": "torn"')  # crash mid-write
    outbox = Outbox(**paths)
    assert outbox.count() == 1  # torn line quarantined on load
    second = _event(2)
    outbox.append(second)
    assert _ids(Outbox(**paths).pending()) == _ids([first, second])


def test_append_after_external_torn_line(paths):
    """A torn line written after load must not merge with the next append."""
    outbox = Outbox(**paths)
    outbox.append(_event(1))
    with open(paths["path"], "a", encoding="utf-8") as fh:
        fh.write('{"torn"')
    outbox.append(_event(2))
    reloaded = Outbox(**paths)
    assert _ids(reloaded.pending()) == _ids([_event(1), _event(2)])


def test_duplicate_ids_in_file_are_collapsed(paths):
    e = _event(1)
    with open(paths["path"], "w", encoding="utf-8") as fh:
        fh.write(json.dumps(e) + "\n")
        fh.write(json.dumps(e) + "\n")
    assert Outbox(**paths).count() == 1


def test_warning_at_warn_threshold(outbox, monkeypatch, caplog):
    monkeypatch.setattr(ckops_outbox, "WARN_PENDING", 3)
    with caplog.at_level(logging.WARNING):
        for i in range(3):
            outbox.append(_event(i))
    assert "reached 3 pending" in caplog.text


def test_refuses_append_when_full(outbox, monkeypatch):
    monkeypatch.setattr(ckops_outbox, "MAX_PENDING", 2)
    outbox.append(_event(1))
    outbox.append(_event(2))
    with pytest.raises(OutboxFull) as info:
        outbox.append(_event(3))
    assert info.value.code == "outbox_full"
    assert outbox.count() == 2


def test_threshold_defaults():
    assert ckops_outbox.WARN_PENDING == 2_000
    assert ckops_outbox.MAX_PENDING == 20_000


def test_files_ready_materials_roundtrip(outbox, paths):
    e = build_event(
        "files_ready", "a/b", "B",
        materials=[{"code": "WHMR16", "description": "Bianco — 16mm",
                    "sheets": 2, "thickness_mm": 16.0,
                    "width_mm": None, "length_mm": None}],
    )
    outbox.append(e)
    assert Outbox(**paths).pending() == [e]


def test_materials_lost_record_sits_next_to_parked_and_survives_restart(paths):
    import os

    outbox = Outbox(**paths)
    assert outbox.materials_lost_count() == 0
    outbox.note_materials_lost("a/b", "HTTP 422")
    outbox.note_materials_lost("a/c", "1 of 3 material lines failed")
    assert outbox.materials_lost_count() == 2
    assert os.path.dirname(outbox.materials_lost_path) == os.path.dirname(
        paths["parked_path"]
    )
    assert Outbox(**paths).materials_lost_count() == 2


def test_byte_cap_default():
    assert ckops_outbox.MAX_OUTBOX_BYTES == 50 * 1024 * 1024


def test_refuses_append_past_byte_cap(outbox, paths, monkeypatch):
    one = len(json.dumps(_event(1), ensure_ascii=False,
                         separators=(",", ":")).encode("utf-8")) + 1
    monkeypatch.setattr(ckops_outbox, "MAX_OUTBOX_BYTES", one * 2 + 10)
    outbox.append(_event(1))
    outbox.append(_event(2))
    with pytest.raises(OutboxFull):
        outbox.append(_event(3))
    assert _ids(outbox.pending()) == _ids([_event(1), _event(2)])
    # A reload counts the bytes on disk too.
    with pytest.raises(OutboxFull):
        Outbox(**paths).append(_event(3))
    # Removing an event frees its bytes.
    outbox.remove([_event(1)["event_id"]])
    assert outbox.append(_event(3)) is True


# -- headroom and refused file (audit r5-2) ------------------------------------


def _fr(n: int) -> dict:
    return build_event(
        "files_ready", f"jobs/fr-{n}", f"FR {n}",
        occurred_at="2026-12-12T08:00:00+10:00",
        materials=[{"code": "WHMR16", "description": "White", "sheets": 2,
                    "thickness_mm": 16, "width_mm": 1830, "length_mm": 3600}],
    )


def _line(event) -> int:
    return len(json.dumps(event, ensure_ascii=False,
                          separators=(",", ":")).encode("utf-8")) + 1


def test_headroom_is_for_events_without_materials(outbox, monkeypatch):
    monkeypatch.setattr(ckops_outbox, "MAX_OUTBOX_BYTES", _line(_event(1)) * 3)
    monkeypatch.setattr(ckops_outbox, "RESERVED_BYTES", _line(_event(1)) * 2)
    with pytest.raises(OutboxFull):
        outbox.append(_fr(1))
    assert outbox.append(_event(1)) is True
    assert outbox.append(_event(2)) is True


def test_refuse_and_requeue_refused(outbox, paths, monkeypatch):
    monkeypatch.setattr(ckops_outbox, "MAX_OUTBOX_BYTES", _line(_event(1)) + 5)
    outbox.append(_event(1))
    assert outbox.refuse(_event(2)) is True
    assert outbox.refuse(_event(3)) is True
    assert outbox.refused_count() == 2
    assert Outbox(**paths).refused_count() == 2

    assert outbox.requeue_refused() == 0  # still full
    assert outbox.refused_count() == 2

    outbox.remove([_event(1)["event_id"]])
    assert outbox.requeue_refused() == 1
    assert _ids(outbox.pending()) == _ids([_event(2)])
    assert outbox.refused_count() == 1

    outbox.remove([_event(2)["event_id"]])
    assert outbox.requeue_refused() == 1
    assert outbox.refused_count() == 0
    assert _ids(outbox.pending()) == _ids([_event(3)])


def test_refused_file_is_bounded(outbox, monkeypatch):
    monkeypatch.setattr(ckops_outbox, "MAX_REFUSED_BYTES", _line(_event(1)) * 2)
    assert outbox.refuse(_event(1)) is True
    assert outbox.refuse(_event(2)) is True
    assert outbox.refuse(_event(3)) is False
    assert outbox.refused_count() == 2


def test_refuse_keeps_no_materials(outbox):
    assert outbox.refuse(_fr(1)) is True
    os.makedirs(os.path.dirname(outbox.refused_path), exist_ok=True)
    with open(outbox.refused_path, encoding="utf-8") as fh:
        (row,) = [json.loads(line) for line in fh if line.strip()]
    assert row["materials"] is None


# -- resend parked and recent events (audit r5-3) ------------------------------


def test_unpark_all_moves_parked_events_back(outbox, paths):
    for i in range(3):
        outbox.append(_event(i))
    outbox.park([_event(0)["event_id"], _event(1)["event_id"]], "bad")
    assert outbox.parked_count() == 2

    assert outbox.unpark_all() == 2

    assert outbox.parked_count() == 0
    assert sorted(_ids(outbox.pending())) == sorted(_ids([_event(i) for i in range(3)]))
    assert Outbox(**paths).parked_count() == 0


def test_unpark_all_keeps_what_does_not_fit(outbox, monkeypatch):
    for i in range(2):
        outbox.append(_event(i))
    outbox.park([_event(0)["event_id"], _event(1)["event_id"]], "bad")
    monkeypatch.setattr(ckops_outbox, "MAX_OUTBOX_BYTES", _line(_event(0)) + 5)

    assert outbox.unpark_all() == 1
    assert outbox.parked_count() == 1
    assert _ids(outbox.pending()) == [_event(0)["event_id"]]


def test_removed_events_go_to_sent_journal_and_can_be_resent(outbox, paths):
    for i in range(3):
        outbox.append(_event(i))
    outbox.remove([_event(0)["event_id"], _event(1)["event_id"]])
    assert outbox.sent_count() == 2

    assert outbox.resend_recent() == 2

    assert sorted(_ids(outbox.pending())) == sorted(_ids([_event(i) for i in range(3)]))
    assert outbox.sent_count() == 0
    assert Outbox(**paths).sent_count() == 0


def test_sent_journal_keeps_its_caps(outbox, monkeypatch):
    monkeypatch.setattr(ckops_outbox, "MAX_SENT_ROWS", 10)
    for i in range(25):
        outbox.append(_event(i))
        outbox.remove([_event(i)["event_id"]])
    assert outbox.sent_count() <= 10
    outbox.resend_recent()
    assert _ids(outbox.pending())[-1] == _event(24)["event_id"]

    monkeypatch.setattr(ckops_outbox, "MAX_SENT_BYTES", _line(_event(0)) * 30)
    for i in range(25, 60):
        outbox.append(_event(i))
        outbox.remove([_event(i)["event_id"]])
    assert os.path.getsize(outbox.sent_path) <= ckops_outbox.MAX_SENT_BYTES
