"""Regression tests for the Phase E review findings.

- safety-1: shutdown does not wait for a full intake backlog; a worker
  that does not stop in time stays referenced.
- safety-2 / delivery-1: a 200 reply that leaves batch events pending
  backs off instead of re-sending at once.
- safety-3 / delivery-2: an outbox read error in the send cycle does not
  end the sync thread.
- parser-1: a UTF-8 BOM is trimmed like JS ``String.trim()``.

All files live under ``tmp_path``; the user's ``~/.jobmanager`` is never used.
"""

from __future__ import annotations

import threading

import pytest

pytest.importorskip("PyQt5.QtCore")
pytest.importorskip("pytestqt")

from PyQt5.QtCore import QObject, pyqtSignal  # noqa: E402

import ckops_bridge  # noqa: E402
import ckops_client  # noqa: E402
from ckops_bridge import CkopsBridge  # noqa: E402
from ckops_client import SendResult  # noqa: E402
from ckops_events import build_event  # noqa: E402
from ckops_outbox import Outbox  # noqa: E402
from ckops_stages import StageRecord  # noqa: E402
from ckops_sync_worker import CkopsSyncWorker, StageRequest  # noqa: E402
from nc_materials import parse_nc_file, parse_nc_header_text  # noqa: E402

OK = ckops_client.OUTCOME_OK
TS = "2026-12-12T08:00:00+10:00"

HEADER = "\n".join([
    "%",
    "O0851 (PATTERN 1 1210 X 2410 X 16.5 SHOPMATERIALS AVAILABLE HMRPB 16.5 WHITE CARCASE)",
    "(CADCODE 24.8.5: 2026-05-25 18:11:47)",
    "(PANEL SIZE X2410 Y1210 Z16.5)",
])


class FakeClient:
    def __init__(self, responder=None):
        self.batches = []
        self._lock = threading.Lock()
        self._responder = responder or (lambda batch, n: _ok_all(batch))

    def send(self, batch):
        with self._lock:
            self.batches.append([e["event_id"] for e in batch])
            n = len(self.batches)
        return self._responder(batch, n)


class FakeClock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


def _ok_all(batch):
    return SendResult(
        outcome=OK,
        remove_ids=frozenset(e["event_id"] for e in batch),
        status_code=200,
    )


def _event(n):
    return build_event("labels_printed", f"job/{n:04d}", f"Job {n}",
                       occurred_at=TS, event_id=f"ev-{n:04d}")


@pytest.fixture
def store(tmp_path):
    outbox = Outbox(
        path=str(tmp_path / "outbox.jsonl"),
        parked_path=str(tmp_path / "parked.jsonl"),
        corrupt_path=str(tmp_path / "corrupt.jsonl"),
    )
    stages = StageRecord(path=str(tmp_path / "stages.json"))
    return outbox, stages


# -- safety-1 ---------------------------------------------------------------


def test_main_loop_drain_stops_when_shutdown_starts(store):
    outbox, stages = store
    worker = CkopsSyncWorker(FakeClient(), outbox, stages)
    for n in range(3):
        worker.submit(StageRequest("labels_printed", f"jobs/{n}", f"Job {n}"))
    worker.stop()

    worker._drain_intake(deadline=None)

    assert worker._intake.qsize() == 3
    assert outbox.count() == 0


def test_final_drain_deadline_counts_from_stop(store):
    outbox, stages = store
    clock = FakeClock()
    worker = CkopsSyncWorker(FakeClient(), outbox, stages, clock=clock,
                             drain_budget=10)
    worker.stop()
    clock.now += 8  # an in-flight send took 8 s after stop()

    assert worker._final_drain_deadline() == 1010.0


def test_final_drain_respects_budget(store):
    outbox, stages = store
    clock = FakeClock()
    worker = CkopsSyncWorker(FakeClient(), outbox, stages, clock=clock,
                             drain_budget=10)
    for n in range(3):
        worker.submit(StageRequest("labels_printed", f"jobs/{n}", f"Job {n}"))
    worker.stop()
    clock.now += 11

    worker._drain_intake(deadline=worker._final_drain_deadline())

    assert worker._intake.qsize() == 3


class _StuckWorker(QObject):
    pendingChanged = pyqtSignal(int)
    parkedChanged = pyqtSignal(int)
    stateChanged = pyqtSignal(str)

    def shutdown(self, timeout_ms: int = 12000) -> bool:
        return False


def test_bridge_keeps_worker_that_did_not_stop(monkeypatch):
    kept: list = []
    monkeypatch.setattr(ckops_bridge, "_UNSTOPPED_WORKERS", kept)
    worker = _StuckWorker()
    bridge = CkopsBridge(worker, client=None,
                         now_fn=lambda: "2026-12-12T01:02:03+00:00")

    bridge.shutdown()

    assert kept == [worker]


# -- safety-2 / delivery-1 --------------------------------------------------


def test_ok_with_missing_result_backs_off(store):
    outbox, stages = store
    clock = FakeClock()
    worker = CkopsSyncWorker(FakeClient(), outbox, stages, clock=clock)
    outbox.append(_event(1))
    batch = outbox.pending(100)
    states = []
    worker.stateChanged.connect(states.append)

    resolved = worker._apply(batch, SendResult(outcome=OK, status_code=200))

    assert resolved is False
    assert worker._next_send_at - clock.now == 30
    assert worker._backoff == 60
    assert outbox.count() == 1
    assert states == ["offline"]

    resolved = worker._apply(batch, _ok_all(batch))
    assert resolved is True
    assert worker._next_send_at == clock.now
    assert worker._backoff == 30
    assert outbox.count() == 0


def test_partial_ok_backs_off_but_stays_ok(store):
    outbox, stages = store
    clock = FakeClock()
    worker = CkopsSyncWorker(FakeClient(), outbox, stages, clock=clock)
    outbox.append(_event(1))
    outbox.append(_event(2))
    batch = outbox.pending(100)
    states = []
    worker.stateChanged.connect(states.append)

    worker._apply(batch, SendResult(outcome=OK, remove_ids=frozenset({"ev-0001"})))

    assert worker._next_send_at - clock.now == 30
    assert [e["event_id"] for e in outbox.pending()] == ["ev-0002"]
    assert states == ["ok"]


def test_remove_failure_backs_off(store, monkeypatch):
    outbox, stages = store
    clock = FakeClock()
    worker = CkopsSyncWorker(FakeClient(), outbox, stages, clock=clock)
    outbox.append(_event(1))
    batch = outbox.pending(100)

    def broken_remove(ids):
        raise OSError("disk full")

    monkeypatch.setattr(outbox, "remove", broken_remove)

    assert worker._apply(batch, _ok_all(batch)) is False
    assert worker._next_send_at - clock.now == 30


def test_ok_that_resolves_nothing_does_not_hot_loop(qtbot, store):
    outbox, stages = store
    client = FakeClient(lambda batch, n: SendResult(outcome=OK, status_code=200))
    worker = CkopsSyncWorker(client, outbox, stages, base_backoff=60)
    outbox.append(_event(1))
    worker.start()
    try:
        qtbot.waitUntil(lambda: bool(client.batches), timeout=3000)
        qtbot.wait(300)
        assert len(client.batches) == 1
        assert outbox.count() == 1
    finally:
        assert worker.shutdown(5000)


# -- safety-3 / delivery-2 --------------------------------------------------


def test_pending_error_does_not_kill_worker(qtbot, store, monkeypatch):
    outbox, stages = store
    real_pending = outbox.pending
    calls = {"n": 0}

    def flaky_pending(limit=None):
        calls["n"] += 1
        if calls["n"] <= 2:
            raise OSError("file locked")
        return real_pending(limit)

    monkeypatch.setattr(outbox, "pending", flaky_pending)
    client = FakeClient()
    worker = CkopsSyncWorker(client, outbox, stages, base_backoff=0.05,
                             max_backoff=0.2)
    states = []
    worker.stateChanged.connect(states.append)
    outbox.append(_event(1))
    worker.start()
    try:
        qtbot.waitUntil(lambda: client.batches == [["ev-0001"]], timeout=3000)
        qtbot.waitUntil(lambda: outbox.count() == 0, timeout=3000)
        assert worker.isRunning()
        assert "offline" in states
    finally:
        assert worker.shutdown(5000)


# -- parser-1 ---------------------------------------------------------------


def test_bom_prefixed_header_parses_like_js():
    plain = parse_nc_header_text(HEADER)
    with_bom = parse_nc_header_text("\ufeff" + HEADER)
    assert with_bom == plain
    assert with_bom.program_number == plain.program_number


def test_bom_prefixed_file_parses(tmp_path):
    path = tmp_path / "sheet.nc"
    path.write_bytes(b"\xef\xbb\xbf" + HEADER.encode("ascii"))
    assert parse_nc_file(str(path)).program_number == \
        parse_nc_header_text(HEADER).program_number


def test_bom_without_percent_line_parses():
    text = "\ufeff" + "\n".join(HEADER.split("\n")[1:])
    assert parse_nc_header_text(text).program_number == \
        parse_nc_header_text(HEADER).program_number
