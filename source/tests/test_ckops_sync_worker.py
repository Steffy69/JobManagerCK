"""Tests for ``source/ckops_sync_worker.CkopsSyncWorker``.

The real ``Outbox`` and ``StageRecord`` run on tmp paths (never the user's
``~/.jobmanager``). A fake client replaces HTTP. Backoff maths runs with a
fake clock; thread tests use short real waits and ``qtbot.waitUntil``.
"""

from __future__ import annotations

import inspect
import json
import io
import tokenize
import threading

import pytest

pytest.importorskip("PyQt5.QtCore")
pytest.importorskip("pytestqt")

import ckops_client  # noqa: E402
import ckops_sync_worker  # noqa: E402
from ckops_client import SendResult  # noqa: E402
from ckops_events import build_event  # noqa: E402
from ckops_outbox import Outbox  # noqa: E402
from ckops_stages import StageRecord  # noqa: E402
from ckops_sync_worker import CkopsSyncWorker, StageRequest  # noqa: E402

OK = ckops_client.OUTCOME_OK
TS = "2026-12-12T08:00:00+10:00"


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------


class FakeClient:
    """Records batches. ``script`` maps call index -> outcome builder."""

    def __init__(self, responder=None):
        self.batches = []
        self._lock = threading.Lock()
        self._responder = responder or (lambda batch, n: ok_all(batch))

    def send(self, batch):
        with self._lock:
            self.batches.append([e["event_id"] for e in batch])
            n = len(self.batches)
        return self._responder(batch, n)

    @property
    def sent_ids(self):
        with self._lock:
            return [i for b in self.batches for i in b]


def ok_all(batch):
    ids = frozenset(e["event_id"] for e in batch)
    return SendResult(outcome=OK, remove_ids=ids, applied_ids=ids, status_code=200)


def duplicate_all(batch):
    ids = frozenset(e["event_id"] for e in batch)
    return SendResult(outcome=OK, remove_ids=ids, status_code=200)


def make_event(n, stage="labels_printed"):
    return build_event(stage, f"job/{n:04d}", f"Job {n}", occurred_at=TS,
                       event_id=f"ev-{n:04d}")


@pytest.fixture
def store(tmp_path):
    outbox = Outbox(
        path=str(tmp_path / "outbox.jsonl"),
        parked_path=str(tmp_path / "parked.jsonl"),
        corrupt_path=str(tmp_path / "corrupt.jsonl"),
    )
    stages = StageRecord(path=str(tmp_path / "stages.json"))
    return outbox, stages


class FakeClock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


@pytest.fixture
def running(qtbot):
    """Start workers and always shut them down."""
    started = []

    def start(worker):
        started.append(worker)
        worker.start()
        return worker

    yield start
    for worker in started:
        assert worker.shutdown(5000)


# ---------------------------------------------------------------------------
# backoff (fake clock, no thread)
# ---------------------------------------------------------------------------


def test_backoff_doubles_to_cap_and_resets(store):
    outbox, stages = store
    clock = FakeClock()
    worker = CkopsSyncWorker(FakeClient(), outbox, stages, clock=clock)
    batch = [make_event(1)]
    retry = SendResult(outcome=ckops_client.OUTCOME_RETRY)

    waits = []
    for _ in range(7):
        worker._apply(batch, retry)
        waits.append(worker._next_send_at - clock.now)
    assert waits == [30, 60, 120, 240, 480, 600, 600]

    worker._apply(batch, SendResult(outcome=OK))
    assert worker._next_send_at == clock.now
    worker._apply(batch, retry)
    assert worker._next_send_at - clock.now == 30


def test_auth_error_waits_max_backoff(store):
    outbox, stages = store
    clock = FakeClock()
    worker = CkopsSyncWorker(FakeClient(), outbox, stages, clock=clock)
    states = []
    worker.stateChanged.connect(states.append)

    worker._apply([make_event(1)], SendResult(outcome=ckops_client.OUTCOME_AUTH_ERROR))

    assert worker._next_send_at - clock.now == 600
    assert states == ["auth_error"]


def test_split_sets_singles_without_backoff(store):
    outbox, stages = store
    clock = FakeClock()
    worker = CkopsSyncWorker(FakeClient(), outbox, stages, clock=clock)
    batch = [make_event(i) for i in range(3)]

    worker._apply(batch, SendResult(outcome=ckops_client.OUTCOME_SPLIT))

    assert worker._singles_left == 3
    assert worker._next_send_at == clock.now


def test_send_due_respects_clock(store):
    outbox, stages = store
    clock = FakeClock()
    worker = CkopsSyncWorker(FakeClient(), outbox, stages, clock=clock)
    worker._apply([make_event(1)], SendResult(outcome=ckops_client.OUTCOME_RETRY))
    assert not worker._send_due()
    clock.now += 30
    assert worker._send_due()


# ---------------------------------------------------------------------------
# thread behaviour
# ---------------------------------------------------------------------------


def test_replay_pending_outbox_on_start(qtbot, store, running):
    outbox, stages = store
    for n in range(3):
        outbox.append(make_event(n))
    client = FakeClient()
    worker = CkopsSyncWorker(client, outbox, stages)
    pending = []
    worker.pendingChanged.connect(pending.append)

    running(worker)

    qtbot.waitUntil(lambda: outbox.count() == 0, timeout=3000)
    assert client.sent_ids == ["ev-0000", "ev-0001", "ev-0002"]
    qtbot.waitUntil(lambda: bool(pending) and pending[-1] == 0, timeout=3000)


def test_fifo_batches_of_100(qtbot, store, running):
    outbox, stages = store
    for n in range(150):
        outbox.append(make_event(n))
    client = FakeClient()

    running(CkopsSyncWorker(client, outbox, stages))

    qtbot.waitUntil(lambda: outbox.count() == 0, timeout=5000)
    assert [len(b) for b in client.batches] == [100, 50]
    assert client.sent_ids == [f"ev-{n:04d}" for n in range(150)]


def test_submit_wakes_idle_worker(qtbot, store, running):
    outbox, stages = store
    client = FakeClient()
    worker = running(CkopsSyncWorker(client, outbox, stages))
    qtbot.wait(100)
    assert client.batches == []

    worker.submit(StageRequest("labels_printed", "jobs/a", "Job A", occurred_at=TS))

    qtbot.waitUntil(lambda: len(client.batches) == 1, timeout=3000)
    assert stages.has("jobs/a", "labels_printed")
    assert outbox.count() == 0


def test_files_ready_reads_materials_on_worker(qtbot, store, running):
    outbox, stages = store
    seen = {}
    material = {"code": "MEL-WHT-16", "description": "White 16", "sheets": 2,
                "thickness_mm": 16, "width_mm": 1830, "length_mm": 3600}

    def materials_fn(paths):
        seen["paths"] = paths
        seen["thread"] = threading.current_thread()
        return [material], ["one warning"]

    bodies = []

    def responder(batch, n):
        bodies.extend(batch)
        return ok_all(batch)

    worker = running(CkopsSyncWorker(FakeClient(responder), outbox, stages,
                                     materials_fn=materials_fn))
    worker.submit(StageRequest("files_ready", "jobs/b", "Job B",
                               nc_paths=("a.nc", "b.nc")))

    qtbot.waitUntil(lambda: bool(bodies), timeout=3000)
    assert seen["paths"] == ["a.nc", "b.nc"]
    assert seen["thread"] is not threading.main_thread()
    assert bodies[0]["materials"] == [material]
    assert bodies[0]["stage"] == "files_ready"


@pytest.mark.parametrize("mode", ["raises", "invalid", "none"])
def test_files_ready_bad_materials_sends_null(qtbot, store, running, mode):
    outbox, stages = store

    def materials_fn(paths):
        if mode == "raises":
            raise RuntimeError("parse crash")
        if mode == "invalid":
            return [{"code": ""}], []
        return None, ["all bad"]

    bodies = []

    def responder(batch, n):
        bodies.extend(batch)
        return ok_all(batch)

    worker = running(CkopsSyncWorker(FakeClient(responder), outbox, stages,
                                     materials_fn=materials_fn))
    worker.submit(StageRequest("files_ready", "jobs/c", "Job C", nc_paths=("x.nc",)))

    qtbot.waitUntil(lambda: bool(bodies), timeout=3000)
    assert bodies[0]["materials"] is None
    assert stages.has("jobs/c", "files_ready")


def test_already_marked_stage_is_skipped(qtbot, store, running):
    outbox, stages = store
    stages.mark("jobs/d", "labels_printed")
    client = FakeClient()
    worker = running(CkopsSyncWorker(client, outbox, stages))

    worker.submit(StageRequest("labels_printed", "jobs/d", "Job D"))
    worker.submit(StageRequest("labels_printed", "", "No ref"))
    qtbot.wait(200)

    assert client.batches == []
    assert outbox.count() == 0


def test_same_request_twice_sends_once(qtbot, store, running):
    outbox, stages = store
    client = FakeClient()
    worker = running(CkopsSyncWorker(client, outbox, stages))

    worker.submit(StageRequest("files_on_usb", "jobs/e", "Job E"))
    worker.submit(StageRequest("files_on_usb", "jobs/e", "Job E"))

    qtbot.waitUntil(lambda: bool(client.batches), timeout=3000)
    qtbot.wait(100)
    assert len(client.sent_ids) == 1


def test_split_then_singles(qtbot, store, running):
    outbox, stages = store
    for n in range(3):
        outbox.append(make_event(n))

    def responder(batch, n):
        if len(batch) > 1:
            return SendResult(outcome=ckops_client.OUTCOME_SPLIT, status_code=422)
        if batch[0]["event_id"] == "ev-0001":
            return SendResult(outcome=ckops_client.OUTCOME_REJECTED,
                              parked=(("ev-0001", "HTTP 422"),), status_code=422)
        return ok_all(batch)

    client = FakeClient(responder)
    worker = CkopsSyncWorker(client, outbox, stages)
    parked = []
    worker.parkedChanged.connect(parked.append)
    running(worker)

    qtbot.waitUntil(lambda: outbox.count() == 0, timeout=3000)
    assert [len(b) for b in client.batches] == [3, 1, 1, 1]
    assert outbox.parked_count() == 1
    qtbot.waitUntil(lambda: bool(parked) and parked[-1] == 1, timeout=3000)


def test_server_rejected_event_is_parked(qtbot, store, running):
    outbox, stages = store
    outbox.append(make_event(1))
    outbox.append(make_event(2))

    def responder(batch, n):
        return SendResult(outcome=OK, remove_ids=frozenset({"ev-0001"}),
                          parked=(("ev-0002", "unknown job"),), status_code=200)

    running(CkopsSyncWorker(FakeClient(responder), outbox, stages))

    qtbot.waitUntil(lambda: outbox.count() == 0, timeout=3000)
    assert outbox.parked_count() == 1


def test_retry_keeps_events_and_reports_offline(qtbot, store, running):
    outbox, stages = store
    outbox.append(make_event(1))
    calls = []

    def responder(batch, n):
        calls.append(n)
        if n == 1:
            return SendResult(outcome=ckops_client.OUTCOME_RETRY)
        return ok_all(batch)

    worker = CkopsSyncWorker(FakeClient(responder), outbox, stages,
                             base_backoff=0.2, max_backoff=0.4)
    states = []
    worker.stateChanged.connect(states.append)
    running(worker)

    qtbot.waitUntil(lambda: "offline" in states, timeout=3000)
    assert outbox.count() in (0, 1)
    qtbot.waitUntil(lambda: outbox.count() == 0, timeout=3000)
    qtbot.waitUntil(lambda: states[-1] == "ok", timeout=3000)
    assert len(calls) == 2


def test_client_exception_is_retry(qtbot, store, running):
    outbox, stages = store
    outbox.append(make_event(1))

    def responder(batch, n):
        raise RuntimeError("boom")

    worker = CkopsSyncWorker(FakeClient(responder), outbox, stages)
    states = []
    worker.stateChanged.connect(states.append)
    running(worker)

    qtbot.waitUntil(lambda: "offline" in states, timeout=3000)
    assert outbox.count() == 1


def test_outbox_and_refused_file_full_does_not_mark_stage(qtbot, store, running, monkeypatch):
    outbox, stages = store
    import ckops_outbox

    def full(event):
        raise ckops_outbox.OutboxFull("full")

    monkeypatch.setattr(outbox, "append", full)
    monkeypatch.setattr(outbox, "refuse", lambda event: False)
    client = FakeClient()
    worker = running(CkopsSyncWorker(client, outbox, stages))
    worker.submit(StageRequest("labels_printed", "jobs/f", "Job F"))
    qtbot.wait(200)

    assert not stages.has("jobs/f", "labels_printed")
    assert client.batches == []


# ---------------------------------------------------------------------------
# stop / shutdown
# ---------------------------------------------------------------------------


def test_shutdown_idle_worker_is_fast(qtbot, store):
    outbox, stages = store
    worker = CkopsSyncWorker(FakeClient(), outbox, stages)
    worker.start()
    qtbot.wait(50)
    assert worker.shutdown(2000)
    assert worker.isFinished()


def test_shutdown_before_start_returns_true(store):
    outbox, stages = store
    worker = CkopsSyncWorker(FakeClient(), outbox, stages)
    assert worker.shutdown(100)


def test_shutdown_drains_intake_without_sending(qtbot, store):
    outbox, stages = store

    def responder(batch, n):
        return SendResult(outcome=ckops_client.OUTCOME_RETRY)

    client = FakeClient(responder)
    worker = CkopsSyncWorker(client, outbox, stages, base_backoff=60)
    outbox.append(make_event(1))
    worker.start()
    qtbot.waitUntil(lambda: bool(client.batches), timeout=3000)

    # Worker now waits 60 s of backoff. Submit and stop at once.
    worker.submit(StageRequest("labels_printed", "jobs/g", "Job G"))
    worker.stop()
    assert worker.wait(3000)

    assert stages.has("jobs/g", "labels_printed")
    assert outbox.count() == 2
    assert len(client.batches) == 1


def test_submit_rejects_wrong_type(store):
    outbox, stages = store
    worker = CkopsSyncWorker(FakeClient(), outbox, stages)
    with pytest.raises(TypeError):
        worker.submit({"stage": "files_ready"})


# ---------------------------------------------------------------------------
# isolation rules
# ---------------------------------------------------------------------------


def test_worker_never_touches_busy_lock_or_widgets():
    source = inspect.getsource(ckops_sync_worker)
    names = {
        tok.string
        for tok in tokenize.generate_tokens(io.StringIO(source).readline)
        if tok.type == tokenize.NAME
    }
    assert "_busy" not in names
    assert "QtWidgets" not in names


def test_worker_signals_exist():
    assert hasattr(CkopsSyncWorker, "pendingChanged")
    assert hasattr(CkopsSyncWorker, "parkedChanged")
    assert hasattr(CkopsSyncWorker, "stateChanged")


# ---------------------------------------------------------------------------
# refused materials: one resend without materials before parking
# ---------------------------------------------------------------------------


_MATERIAL = {"code": "WHMR16", "description": "White HMR", "sheets": 2,
             "thickness_mm": 16, "width_mm": 1830, "length_mm": 3600}


def _files_ready_event():
    return build_event("files_ready", "job/0001", "Job 1", occurred_at=TS,
                       event_id="ev-fr", materials=[dict(_MATERIAL)])


def _refused(batch):
    event_id = batch[0]["event_id"]
    return SendResult(outcome=ckops_client.OUTCOME_REJECTED,
                      parked=((event_id, "HTTP 422"),), status_code=422)


def _materials_worker(store, responses):
    outbox, stages = store
    sent = []

    def responder(batch, n):
        sent.append([dict(e) for e in batch])
        return responses[n - 1](batch)

    worker = CkopsSyncWorker(FakeClient(responder), outbox, stages,
                             clock=FakeClock())
    return worker, sent


def test_refused_materials_resent_once_without_materials(store):
    outbox, _stages = store
    event = _files_ready_event()
    outbox.append(event)
    worker, sent = _materials_worker(store, [_refused, ok_all])

    worker._apply([event], worker._send([event]))

    assert len(sent) == 2
    assert sent[0][0]["materials"] == [_MATERIAL]
    assert sent[1][0]["materials"] is None
    assert sent[1][0]["event_id"] == "ev-fr"
    assert outbox.count() == 0
    assert outbox.parked_count() == 0
    assert outbox.materials_lost_count() == 1


def test_second_refusal_parks_event(store):
    outbox, _stages = store
    event = _files_ready_event()
    outbox.append(event)
    worker, sent = _materials_worker(store, [_refused, _refused])

    worker._apply([event], worker._send([event]))

    assert len(sent) == 2
    assert outbox.count() == 0
    assert outbox.parked_count() == 1
    assert outbox.materials_lost_count() == 0


def test_refused_event_without_materials_is_not_resent(store):
    outbox, _stages = store
    event = make_event(1)
    outbox.append(event)
    worker, sent = _materials_worker(store, [_refused, ok_all])

    worker._apply([event], worker._send([event]))

    assert len(sent) == 1
    assert outbox.parked_count() == 1


def test_null_resend_answered_duplicate_records_no_loss(store):
    outbox, _stages = store
    event = _files_ready_event()
    outbox.append(event)
    worker, sent = _materials_worker(store, [_refused, duplicate_all])

    worker._apply([event], worker._send([event]))

    assert len(sent) == 2
    assert outbox.count() == 0
    assert outbox.materials_lost_count() == 0


def test_resend_recent_of_a_stored_event_records_no_loss(store):
    outbox, _stages = store
    event = _files_ready_event()
    outbox.append(event)
    worker, _sent = _materials_worker(
        store, [_refused, ok_all, _refused, duplicate_all])
    worker._apply([event], worker._send([event]))
    assert outbox.materials_lost_count() == 1

    worker.request_resend_recent()
    worker._handle_resend_requests()
    batch = outbox.pending(1)
    worker._apply(batch, worker._send(batch))

    assert outbox.count() == 0
    assert outbox.materials_lost_count() == 1


def test_null_resend_fires_materials_lost_signal(store):
    outbox, _stages = store
    event = _files_ready_event()
    outbox.append(event)
    worker, _sent = _materials_worker(store, [_refused, ok_all])
    lost = []
    worker.materialsLostChanged.connect(lost.append)

    worker._apply([event], worker._send([event]))

    assert lost and lost[-1] == 1
    with open(outbox.materials_lost_path, encoding="utf-8") as fh:
        record = fh.read()
    assert "job/0001" in record and "WHMR16" not in record


def test_one_bad_line_of_three_sends_the_other_two(store, caplog):
    outbox, stages = store
    good = dict(_MATERIAL)
    bad = {**_MATERIAL, "code": "BAD", "width_mm": 100001}
    other = {**_MATERIAL, "code": "OTHER"}
    worker = CkopsSyncWorker(FakeClient(), outbox, stages, clock=FakeClock(),
                             materials_fn=lambda paths: ([good, bad, other], []))
    lost = []
    worker.materialsLostChanged.connect(lost.append)

    with caplog.at_level("WARNING", logger="ckops_sync_worker"):
        worker._process(StageRequest("files_ready", "jobs/m", "Job M",
                                     nc_paths=("x.nc",)))

    (event,) = outbox.pending()
    assert [m["code"] for m in event["materials"]] == ["WHMR16", "OTHER"]
    assert outbox.materials_lost_count() == 1
    assert lost and lost[-1] == 1
    warnings = [r.getMessage() for r in caplog.records]
    assert any("materials[1]" in w for w in warnings)
    assert not any("100001" in w for w in warnings)


def test_all_lines_bad_sends_null_and_counts(store):
    outbox, stages = store
    worker = CkopsSyncWorker(FakeClient(), outbox, stages, clock=FakeClock(),
                             materials_fn=lambda paths: ([{"code": ""}], []))

    worker._process(StageRequest("files_ready", "jobs/n", "Job N",
                                 nc_paths=("x.nc",)))

    (event,) = outbox.pending()
    assert event["materials"] is None
    assert outbox.materials_lost_count() == 1


# ---------------------------------------------------------------------------
# server budget of new materials per batch (audit r4-1)
# ---------------------------------------------------------------------------


class BudgetSession:
    """Fake CK OPS ingest: max 200 new material codes per batch, like
    ``backend/app/api/ingest.py`` (rejected event adds nothing)."""

    def __init__(self):
        self.known = set()
        self.bodies = []

    def post(self, url, json=None, headers=None, timeout=None,
             allow_redirects=True, stream=False):
        self.bodies.append(json["events"])
        added_total = 0
        out = []
        for event in json["events"]:
            codes = {m["code"] for m in event.get("materials") or []}
            new = codes - self.known
            if added_total + len(new) > 200:
                out.append({"event_id": event["event_id"], "status": "rejected",
                            "detail": ckops_client.DETAIL_BATCH_BUDGET})
                continue
            added_total += len(new)
            self.known |= new
            out.append({"event_id": event["event_id"], "status": "applied",
                        "detail": ""})
        return _Resp({"results": out})


class _Resp:
    status_code = 200

    def __init__(self, body):
        self._body = body

    def iter_content(self, chunk_size=1):
        yield json.dumps(self._body).encode("utf-8")

    def close(self):
        pass


def _named_event(n, names):
    materials = [{**_MATERIAL, "code": f"M{n:03d}-{i:03d}"} for i in range(names)]
    return build_event("files_ready", f"job/{n:04d}", f"Job {n}",
                       occurred_at=TS, event_id=f"ev-{n:04d}",
                       materials=materials)


def _budget_worker(store):
    outbox, stages = store
    session = BudgetSession()
    client = ckops_client.CkopsClient("http://ckops.test", "k", session=session)
    worker = CkopsSyncWorker(client, outbox, stages, clock=FakeClock())
    return worker, session


def test_backlog_over_batch_budget_is_all_applied(store):
    outbox, _stages = store
    for n in range(11):
        outbox.append(_named_event(n, 20))
    worker, session = _budget_worker(store)

    for _ in range(5):
        worker._safe_send_cycle()

    assert outbox.count() == 0
    assert outbox.parked_count() == 0
    assert outbox.materials_lost_count() == 0
    assert len(session.known) == 220


def test_single_event_over_budget_is_sent_without_materials(store):
    outbox, _stages = store
    outbox.append(_named_event(1, 250))
    worker, session = _budget_worker(store)

    worker._safe_send_cycle()

    assert outbox.count() == 0
    assert outbox.parked_count() == 0
    assert outbox.materials_lost_count() == 1
    assert session.bodies[-1][0]["materials"] is None


# ---------------------------------------------------------------------------
# per-event size cap (audit r4-3)
# ---------------------------------------------------------------------------


def test_event_cap_is_below_server_body_limit():
    assert ckops_sync_worker.MAX_EVENT_BYTES < 2 * 1024 * 1024


def test_too_large_event_is_queued_without_materials(store, monkeypatch):
    outbox, stages = store
    monkeypatch.setattr(ckops_sync_worker, "MAX_EVENT_BYTES", 2_000)
    materials = [{**_MATERIAL, "code": f"C{i:03d}"} for i in range(30)]
    worker = CkopsSyncWorker(FakeClient(), outbox, stages, clock=FakeClock(),
                             materials_fn=lambda paths: (materials, []))

    worker._process(StageRequest("files_ready", "jobs/big", "Job Big",
                                 nc_paths=("x.nc",)))

    (event,) = outbox.pending()
    assert event["materials"] is None
    assert outbox.materials_lost_count() == 1
    with open(outbox.materials_lost_path, encoding="utf-8") as fh:
        assert "too large" in fh.read()


def test_event_under_cap_keeps_materials(store):
    outbox, stages = store
    worker = CkopsSyncWorker(FakeClient(), outbox, stages, clock=FakeClock(),
                             materials_fn=lambda paths: ([dict(_MATERIAL)], []))

    worker._process(StageRequest("files_ready", "jobs/s", "Job S",
                                 nc_paths=("x.nc",)))

    (event,) = outbox.pending()
    assert event["materials"] == [_MATERIAL]
    assert outbox.materials_lost_count() == 0


# ---------------------------------------------------------------------------
# read timeout / poison event (audit r5-1)
# ---------------------------------------------------------------------------

TIMEOUT = ckops_client.OUTCOME_TIMEOUT


def _fr_event(n):
    return build_event("files_ready", f"job/{n:04d}", f"Job {n}", occurred_at=TS,
                       event_id=f"ev-{n:04d}", materials=[dict(_MATERIAL)])


def _poison_responder(poison_id):
    """Times out on any request that holds the poison event with materials."""
    def respond(batch, n):
        if any(e["event_id"] == poison_id and e.get("materials") for e in batch):
            return SendResult(outcome=TIMEOUT, detail="network: ReadTimeout")
        return ok_all(batch)
    return respond


class RecordingClient(FakeClient):
    def send(self, batch):
        self.bodies = getattr(self, "bodies", [])
        self.bodies.append([dict(e) for e in batch])
        return super().send(batch)


def _drive(worker, clock, cycles):
    for _ in range(cycles):
        clock.now = max(clock.now, worker._next_send_at)
        worker._safe_send_cycle()


def test_timeout_on_batch_splits_into_singles(store):
    outbox, stages = store
    for n in range(3):
        outbox.append(make_event(n))
    worker = CkopsSyncWorker(FakeClient(), outbox, stages, clock=FakeClock())

    worker._apply(outbox.pending(), SendResult(outcome=TIMEOUT))

    assert worker._singles_left == 3


def test_5xx_on_batch_splits_into_singles(store):
    outbox, stages = store
    for n in range(3):
        outbox.append(make_event(n))
    worker = CkopsSyncWorker(FakeClient(), outbox, stages, clock=FakeClock())

    worker._apply(outbox.pending(),
                  SendResult(outcome=ckops_client.OUTCOME_RETRY, status_code=503))

    assert worker._singles_left == 3


def test_connection_error_on_batch_does_not_split(store):
    outbox, stages = store
    for n in range(3):
        outbox.append(make_event(n))
    worker = CkopsSyncWorker(FakeClient(), outbox, stages, clock=FakeClock())
    states = []
    worker.stateChanged.connect(states.append)

    worker._apply(outbox.pending(), SendResult(outcome=ckops_client.OUTCOME_RETRY))

    assert worker._singles_left == 0
    assert states == ["offline"]


def test_timeout_on_single_reports_not_accepted(store):
    outbox, stages = store
    outbox.append(make_event(1))
    worker = CkopsSyncWorker(FakeClient(), outbox, stages, clock=FakeClock())
    states = []
    worker.stateChanged.connect(states.append)

    worker._apply(outbox.pending(), SendResult(outcome=TIMEOUT))

    assert states == ["not_accepted"]


def test_poison_single_is_sent_without_materials_after_three_timeouts(store):
    outbox, stages = store
    outbox.append(_fr_event(1))
    outbox.append(make_event(2))
    outbox.append(make_event(3))
    clock = FakeClock()
    client = RecordingClient(_poison_responder("ev-0001"))
    worker = CkopsSyncWorker(client, outbox, stages, clock=clock)

    _drive(worker, clock, 8)

    assert outbox.count() == 0
    assert outbox.parked_count() == 0
    assert outbox.materials_lost_count() == 1
    poison_sends = [b for b in client.bodies
                    if len(b) == 1 and b[0]["event_id"] == "ev-0001"]
    assert [b[0]["materials"] is None for b in poison_sends] == [
        False, False, False, True]
    with open(outbox.materials_lost_path, encoding="utf-8") as fh:
        assert "timed out" in fh.read()


def test_connection_error_never_triggers_null_resend(store):
    outbox, stages = store
    outbox.append(_fr_event(1))
    clock = FakeClock()
    client = RecordingClient(
        lambda batch, n: SendResult(outcome=ckops_client.OUTCOME_RETRY))
    worker = CkopsSyncWorker(client, outbox, stages, clock=clock)

    _drive(worker, clock, 6)

    assert outbox.count() == 1
    assert outbox.materials_lost_count() == 0
    assert all(b[0]["materials"] is not None for b in client.bodies)


def test_timeout_count_resets_on_other_answer(store):
    outbox, stages = store
    outbox.append(_fr_event(1))
    clock = FakeClock()
    answers = iter([TIMEOUT, TIMEOUT, ckops_client.OUTCOME_RETRY, TIMEOUT, TIMEOUT])
    client = RecordingClient(lambda batch, n: SendResult(outcome=next(answers)))
    worker = CkopsSyncWorker(client, outbox, stages, clock=clock)

    _drive(worker, clock, 5)

    assert all(b[0]["materials"] is not None for b in client.bodies)
    assert outbox.materials_lost_count() == 0


def test_event_over_edge_tape_cap_is_queued_without_materials(store):
    outbox, stages = store
    materials = [
        {**_MATERIAL, "code": f"C{m:03d}", "edge_tapes": [
            {"raw_name": f"T{m:03d}-{t:02d}", "edges": 1, "length_mm": 100}
            for t in range(45)]}
        for m in range(500)
    ]
    worker = CkopsSyncWorker(FakeClient(), outbox, stages, clock=FakeClock(),
                             materials_fn=lambda paths: (materials, []))

    worker._process(StageRequest("files_ready", "jobs/tapes", "Job Tapes",
                                 nc_paths=("x.nc",)))

    (event,) = outbox.pending()
    assert event["materials"] is None
    assert outbox.materials_lost_count() == 1
    with open(outbox.materials_lost_path, encoding="utf-8") as fh:
        assert "edge tape" in fh.read()


# ---------------------------------------------------------------------------
# full outbox (audit r5-2)
# ---------------------------------------------------------------------------


def _fill(outbox, monkeypatch, room):
    """Cap the outbox so it holds one labels event plus ``room`` bytes."""
    import ckops_outbox

    outbox.append(make_event(900))
    used = len(json.dumps(make_event(900), ensure_ascii=False,
                          separators=(",", ":")).encode("utf-8")) + 1
    monkeypatch.setattr(ckops_outbox, "MAX_OUTBOX_BYTES", used + room)
    monkeypatch.setattr(ckops_outbox, "RESERVED_BYTES", 0)


def test_full_outbox_leaves_files_ready_for_the_next_scan(store, monkeypatch):
    import ckops_outbox

    outbox, stages = store
    _fill(outbox, monkeypatch, room=400)
    materials = [{**_MATERIAL, "code": f"C{i:03d}"} for i in range(30)]
    worker = CkopsSyncWorker(FakeClient(), outbox, stages, clock=FakeClock(),
                             materials_fn=lambda paths: (materials, []))
    request = StageRequest("files_ready", "jobs/fr", "Job FR",
                           nc_paths=("x.nc",))

    worker._process(request)

    assert [e["jmck_ref"] for e in outbox.pending()] == ["job/0900"]
    assert outbox.refused_count() == 0
    assert outbox.materials_lost_count() == 0
    assert not stages.has("jobs/fr", "files_ready")

    monkeypatch.setattr(ckops_outbox, "MAX_OUTBOX_BYTES", 10 * 1024 * 1024)
    worker._process(request)  # the next scan, with space again

    event = outbox.pending()[-1]
    assert event["jmck_ref"] == "jobs/fr"
    assert len(event["materials"]) == 30
    assert stages.has("jobs/fr", "files_ready")


def test_full_outbox_keeps_labels_printed_in_refused_file(store, monkeypatch, qtbot):
    outbox, stages = store
    _fill(outbox, monkeypatch, room=60)
    clock = FakeClock()
    worker = CkopsSyncWorker(FakeClient(), outbox, stages, clock=clock)
    refused = []
    worker.refusedChanged.connect(refused.append)

    worker._process(StageRequest("labels_printed", "jobs/lp", "Job LP"))

    assert outbox.refused_count() == 1
    assert refused[-1] == 1
    assert stages.has("jobs/lp", "labels_printed")

    from ckops_status_widget import CkopsStatusWidget

    widget = CkopsStatusWidget()
    qtbot.addWidget(widget)
    widget.on_state_changed("offline")
    widget.on_refused_changed(1)
    assert widget.text() == "CK OPS outbox full - 1 waiting"

    worker._safe_send_cycle()  # sends ev-0900 and frees the space
    clock.now = worker._next_send_at
    worker._safe_send_cycle()  # requeues and sends the refused event

    assert outbox.refused_count() == 0
    assert outbox.count() == 0
    assert refused[-1] == 0
    assert worker._client.sent_ids[-1] == build_event(
        "labels_printed", "jobs/lp", "Job LP")["event_id"]


# ---------------------------------------------------------------------------
# resend parked / recent events (audit r5-3)
# ---------------------------------------------------------------------------


def test_resend_parked_moves_them_back_and_duplicate_removes(store):
    outbox, stages = store
    outbox.append(make_event(1))
    outbox.park(["ev-0001"], "forged reject")
    clock = FakeClock()
    clock.now = 5000.0
    client = FakeClient(lambda batch, n: SendResult(
        outcome=OK, remove_ids=frozenset(e["event_id"] for e in batch),
        status_code=200))
    worker = CkopsSyncWorker(client, outbox, stages, clock=clock)
    worker._next_send_at = clock.now + 300
    parked = []
    worker.parkedChanged.connect(parked.append)

    worker.request_resend_parked()
    worker._handle_resend_requests()

    assert outbox.parked_count() == 0
    assert outbox.count() == 1
    assert parked[-1] == 0
    assert worker._send_due()
    worker._safe_send_cycle()
    assert outbox.count() == 0


def test_resend_recent_moves_sent_events_back(store):
    outbox, stages = store
    outbox.append(make_event(1))
    outbox.remove(["ev-0001"])  # e.g. a forged "applied"
    worker = CkopsSyncWorker(FakeClient(), outbox, stages, clock=FakeClock())

    worker.request_resend_recent()
    worker._handle_resend_requests()

    assert [e["event_id"] for e in outbox.pending()] == ["ev-0001"]


def test_no_resend_without_request(store):
    outbox, stages = store
    outbox.append(make_event(1))
    outbox.park(["ev-0001"], "bad")
    worker = CkopsSyncWorker(FakeClient(), outbox, stages, clock=FakeClock())

    worker._handle_resend_requests()

    assert outbox.parked_count() == 1


# ---------------------------------------------------------------------------
# error reports and heartbeat (CK OPS Diagnostics)
# ---------------------------------------------------------------------------

class DiagClient(FakeClient):
    def __init__(self):
        super().__init__()
        self.reports = []

    def send_diagnostics(self, events):
        self.reports.append(list(events))
        return True


def test_reports_and_heartbeat_are_sent_at_most_every_minute(store, tmp_path):
    from diag_outbox import DiagOutbox

    outbox, stages = store
    clock = FakeClock()
    box = DiagOutbox(str(tmp_path / "diag.jsonl"))
    box.add({"app": "jobmanagerck", "kind": "log", "message": "x"})
    client = DiagClient()
    worker = CkopsSyncWorker(client, outbox, stages, clock=clock, diag=box, version="2.6.0")
    worker._diag_cycle()
    sent = client.reports[0]
    assert [e["kind"] for e in sent] == ["heartbeat", "log"]
    assert sent[0]["context"] == {"pending": 0, "parked": 0, "refused": 0, "materials_lost": 0}
    assert sent[0]["version"] == "2.6.0" and box.count() == 0
    box.add({"app": "jobmanagerck", "kind": "log", "message": "y"})
    clock.now += 30
    worker._diag_cycle()
    assert len(client.reports) == 1  # not yet due
    clock.now += 31
    worker._diag_cycle()
    assert [e["kind"] for e in client.reports[1]] == ["log"]  # no heartbeat before 30 min


def test_reports_wait_while_ckops_is_offline(store, tmp_path):
    from diag_outbox import DiagOutbox

    outbox, stages = store
    box = DiagOutbox(str(tmp_path / "diag.jsonl"))
    box.add({"app": "jobmanagerck", "kind": "log", "message": "x"})
    client = DiagClient()
    worker = CkopsSyncWorker(client, outbox, stages, clock=FakeClock(), diag=box)
    worker._last_state = "offline"
    worker._diag_cycle()
    assert client.reports == [] and box.count() == 1


def test_no_reports_after_stop(store, tmp_path):
    from diag_outbox import DiagOutbox

    outbox, stages = store
    box = DiagOutbox(str(tmp_path / "diag.jsonl"))
    box.add({"app": "jobmanagerck", "kind": "log", "message": "x"})
    client = DiagClient()
    worker = CkopsSyncWorker(client, outbox, stages, clock=FakeClock(), diag=box)
    worker._stopping.set()
    worker._diag_cycle()
    assert client.reports == [] and box.count() == 1


def test_no_diag_means_no_wake_up(store):
    outbox, stages = store
    worker = CkopsSyncWorker(FakeClient(), outbox, stages, clock=FakeClock())
    assert worker._wait_timeout() is None
