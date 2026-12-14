"""Tests for source/ckops_bridge.py, ckops_status_widget.py and the
JobManager hooks that call the bridge."""

from __future__ import annotations

import logging
import os

import pytest

pytest.importorskip("PyQt5.QtWidgets")

from PyQt5.QtCore import QObject, pyqtSignal  # noqa: E402
from PyQt5.QtWidgets import QStatusBar  # noqa: E402

import ckops_bridge  # noqa: E402
from ckops_bridge import (  # noqa: E402
    ACTION_MOVED_TO_PRINTED,
    ACTION_NC_COPIED,
    ACTION_PRINTED,
    ACTION_TRANSFERRED,
    CkopsBridge,
    NullBridge,
)
# The autouse conftest fixture patches ckops_bridge.create_bridge per test.
# This name is bound at import time, so it is the real function.
from ckops_bridge import create_bridge as real_create_bridge  # noqa: E402
from ckops_status_widget import (  # noqa: E402
    CkopsStatusWidget,
    parked_tooltip,
    status_text,
)
from ckops_sync_worker import StageRequest  # noqa: E402
from job_scanner import Job  # noqa: E402
from job_types import JobFiles, JobType  # noqa: E402
from settings import AppSettings  # noqa: E402

KEY = "sk-test-secret-123456"
URL = "https://ckops.example.test"


class FakeWorker(QObject):
    pendingChanged = pyqtSignal(int)
    parkedChanged = pyqtSignal(int)
    materialsLostChanged = pyqtSignal(int)
    refusedChanged = pyqtSignal(int)
    stateChanged = pyqtSignal(str)
    stageNotKept = pyqtSignal(str, str)

    def __init__(self) -> None:
        super().__init__()
        self.requests: list[StageRequest] = []
        self.started = 0
        self.shutdowns = 0
        self.resends: list[str] = []

    def request_resend_parked(self) -> None:
        self.resends.append("parked")

    def request_resend_recent(self) -> None:
        self.resends.append("recent")

    def submit(self, request: StageRequest) -> None:
        assert isinstance(request, StageRequest)
        self.requests.append(request)

    def start(self) -> None:
        self.started += 1

    def shutdown(self, timeout_ms: int = 12000) -> bool:
        self.shutdowns += 1
        return True


class FakeClient:
    def __init__(self) -> None:
        self.closed = 0

    def close(self) -> None:
        self.closed += 1


def _job(
    name: str,
    *,
    folder: str = "Cabinetry Online",
    path: str | None = None,
    job_type: JobType = JobType.CABINETRY_ONLINE,
    nc: tuple = ("a.nc",),
    mdb: tuple = (),
    is_printed: bool = False,
) -> Job:
    base = path or (
        rf"S:\Jobs\Printed\{name}" if is_printed else rf"S:\Jobs\{folder}\{name}"
    )
    files = JobFiles(
        nc_files=tuple(rf"{base}\{n}" for n in nc),
        mdb_files=tuple(rf"{base}\{m}" for m in mdb),
        wmf_files=(),
        ljd_files=(),
        emf_files=(),
    )
    return Job(
        name=name,
        path=base,
        job_type=job_type,
        files=files,
        source_folder="Printed" if is_printed else folder,
        display_name=name,
        is_printed=is_printed,
    )


@pytest.fixture()
def bridge():
    worker = FakeWorker()
    client = FakeClient()
    b = CkopsBridge(worker, client=client, now_fn=lambda: "2026-12-12T01:02:03+00:00")
    return b, worker, client


# -- files_ready: two-scan rule ---------------------------------------------


def test_files_ready_needs_two_identical_scans(bridge):
    b, worker, _ = bridge
    job = _job("Smith Kitchen", nc=("1.nc", "2.nc"), mdb=("12345.mdb",))
    b.on_jobs_scanned([job])
    assert worker.requests == []
    b.on_jobs_scanned([job])
    assert len(worker.requests) == 1
    req = worker.requests[0]
    assert req.stage == "files_ready"
    assert req.jmck_ref == "cabinetry online/smith kitchen"
    assert req.job_name == "Smith Kitchen"
    assert req.co_job_id == "12345"
    assert req.customer is None
    assert req.occurred_at is None
    assert req.nc_paths == job.files.nc_files


def test_files_ready_waits_while_nc_set_changes(bridge):
    b, worker, _ = bridge
    b.on_jobs_scanned([_job("J", nc=("1.nc",))])
    b.on_jobs_scanned([_job("J", nc=("1.nc", "2.nc"))])
    assert worker.requests == []
    b.on_jobs_scanned([_job("J", nc=("1.nc", "2.nc"))])
    assert len(worker.requests) == 1
    assert len(worker.requests[0].nc_paths) == 2


def test_files_ready_nc_set_compare_ignores_case(bridge):
    b, worker, _ = bridge
    b.on_jobs_scanned([_job("J", nc=("A.NC",))])
    b.on_jobs_scanned([_job("J", nc=("a.nc",))])
    assert len(worker.requests) == 1


def test_files_ready_gap_scan_resets_rule(bridge):
    b, worker, _ = bridge
    job = _job("J")
    b.on_jobs_scanned([job])
    b.on_jobs_scanned([])  # job missing from one scan
    b.on_jobs_scanned([job])
    assert worker.requests == []
    b.on_jobs_scanned([job])
    assert len(worker.requests) == 1


def test_files_ready_skips_job_without_nc(bridge):
    b, worker, _ = bridge
    job = _job("No NC", nc=())
    for _ in range(3):
        b.on_jobs_scanned([job])
    assert worker.requests == []


def test_files_ready_skips_printed_jobs(bridge):
    b, worker, _ = bridge
    job = _job("Old", is_printed=True)
    for _ in range(3):
        b.on_jobs_scanned([job])
    assert worker.requests == []


def test_files_ready_deduped_within_session(bridge):
    b, worker, _ = bridge
    job = _job("J")
    for _ in range(6):
        b.on_jobs_scanned([job])
    assert len(worker.requests) == 1


def test_custom_design_job_has_no_co_job_id(bridge):
    b, worker, _ = bridge
    job = _job("CD", folder="Custom Design", job_type=JobType.CUSTOM_DESIGN)
    b.on_jobs_scanned([job])
    b.on_jobs_scanned([job])
    assert worker.requests[0].jmck_ref == "custom design/cd"
    assert worker.requests[0].co_job_id is None


def test_dropped_job_outside_jobs_root_skipped_and_logged_once(bridge, caplog):
    b, worker, _ = bridge
    job = _job("Dropped", path=r"D:\Elsewhere\Dropped")
    with caplog.at_level(logging.INFO, logger="ckops_bridge"):
        for _ in range(4):
            b.on_jobs_scanned([job])
        b.on_job_action(ACTION_PRINTED, job)
    assert worker.requests == []
    skips = [r for r in caplog.records if "outside" in r.getMessage()]
    # One for files_ready (scan) and the path is then known: the action
    # hook does not log the same path again.
    assert len(skips) == 1


# -- job actions ------------------------------------------------------------


def test_print_success_sends_labels_printed(bridge):
    b, worker, _ = bridge
    job = _job("CD", folder="Custom Design", job_type=JobType.CUSTOM_DESIGN)
    b.on_job_action(ACTION_PRINTED, job)
    assert len(worker.requests) == 1
    req = worker.requests[0]
    assert req.stage == "labels_printed"
    assert req.jmck_ref == "custom design/cd"
    assert req.occurred_at == "2026-12-12T01:02:03+00:00"
    assert req.nc_paths == ()


def test_usb_copy_sends_files_on_usb_once(bridge):
    b, worker, _ = bridge
    job = _job("J")
    b.on_job_action(ACTION_NC_COPIED, job)
    b.on_job_action(ACTION_NC_COPIED, job)
    assert [r.stage for r in worker.requests] == ["files_on_usb"]


def test_transfer_sends_nothing(bridge):
    b, worker, _ = bridge
    b.on_job_action(ACTION_TRANSFERRED, _job("J"))
    b.on_job_action("unknown", _job("J"))
    assert worker.requests == []


def test_move_to_printed_sends_labels_printed_for_co_only(bridge):
    b, worker, _ = bridge
    co = _job("CO Job", mdb=("777.mdb",))
    cd = _job("CD Job", folder="Custom Design", job_type=JobType.CUSTOM_DESIGN)
    b.on_job_action(ACTION_MOVED_TO_PRINTED, co)
    b.on_job_action(ACTION_MOVED_TO_PRINTED, cd)
    assert len(worker.requests) == 1
    req = worker.requests[0]
    assert req.stage == "labels_printed"
    assert req.jmck_ref == "cabinetry online/co job"
    assert req.co_job_id == "777"


def test_co_print_then_move_sends_labels_printed_once(bridge):
    b, worker, _ = bridge
    co = _job("CO Job")
    b.on_job_action(ACTION_PRINTED, co)
    b.on_job_action(ACTION_MOVED_TO_PRINTED, co)
    assert [r.stage for r in worker.requests] == ["labels_printed"]


def test_printed_job_uses_ref_seen_in_scan(bridge):
    b, worker, _ = bridge
    b.on_jobs_scanned([_job("Smith", folder="Custom Design",
                            job_type=JobType.CABINETRY_ONLINE)])
    printed = _job("Smith", is_printed=True)
    b.on_job_action(ACTION_NC_COPIED, printed)
    assert worker.requests[0].jmck_ref == "custom design/smith"


def test_printed_job_without_scan_uses_type_folder(bridge):
    b, worker, _ = bridge
    co = _job("A", is_printed=True, job_type=JobType.CABINETRY_ONLINE)
    cd = _job("B", is_printed=True, job_type=JobType.CUSTOM_DESIGN)
    b.on_job_action(ACTION_NC_COPIED, co)
    b.on_job_action(ACTION_NC_COPIED, cd)
    assert [r.jmck_ref for r in worker.requests] == [
        "cabinetry online/a",
        "custom design/b",
    ]


def test_bridge_never_raises_into_window(bridge):
    b, worker, _ = bridge

    def boom(_request):
        raise RuntimeError("worker gone")

    worker.submit = boom
    job = _job("J")
    b.on_jobs_scanned([job])
    b.on_jobs_scanned([job])
    b.on_job_action(ACTION_PRINTED, job)
    b.on_jobs_scanned([object()])  # malformed job


# -- lifecycle --------------------------------------------------------------


def test_start_installs_widget_then_starts_worker(qtbot, bridge):
    b, worker, _ = bridge
    bar = QStatusBar()
    qtbot.addWidget(bar)
    b.start(bar)
    assert worker.started == 1
    widget = b.status_widget
    assert isinstance(widget, CkopsStatusWidget)
    assert widget.parent() is bar
    worker.pendingChanged.emit(3)
    assert widget.text() == "CK OPS: 3 pending"
    worker.stateChanged.emit("offline")
    assert widget.text() == "CK OPS offline (3)"
    worker.parkedChanged.emit(2)
    assert widget.toolTip().startswith("CK OPS: 2 parked events")
    assert "Right-click" in widget.toolTip()
    worker.materialsLostChanged.emit(1)
    assert "materials not sent: 1" in widget.toolTip()
    assert "materials not sent" in widget.text()


def test_shutdown_is_idempotent_and_stops_hooks(bridge):
    b, worker, client = bridge
    b.shutdown()
    b.shutdown()
    assert worker.shutdowns == 1
    assert client.closed == 1
    b.on_job_action(ACTION_PRINTED, _job("J"))
    assert worker.requests == []


def test_null_bridge_does_nothing(qtbot):
    bar = QStatusBar()
    qtbot.addWidget(bar)
    nb = NullBridge()
    nb.start(bar)
    nb.on_jobs_scanned([_job("J")])
    nb.on_job_action(ACTION_PRINTED, _job("J"))
    nb.shutdown()
    assert bar.findChildren(CkopsStatusWidget) == []
    assert nb.enabled is False


# -- create_bridge ------------------------------------------------------------


def _paths(tmp_path):
    return {
        "outbox_path": str(tmp_path / "ckops_outbox.jsonl"),
        "parked_path": str(tmp_path / "ckops_parked.jsonl"),
        "corrupt_path": str(tmp_path / "ckops_outbox.corrupt.jsonl"),
        "stages_path": str(tmp_path / "ckops_stages.json"),
    }


def test_create_bridge_disabled_returns_null_and_creates_nothing(tmp_path):
    settings = AppSettings(ckops_enabled=False, ckops_url=URL, ckops_api_key=KEY)
    result = real_create_bridge(settings, **_paths(tmp_path))
    assert isinstance(result, NullBridge)
    assert os.listdir(tmp_path) == []


def test_create_bridge_default_settings_is_null():
    assert isinstance(real_create_bridge(AppSettings()), NullBridge)


def test_create_bridge_enabled_builds_real_bridge(tmp_path, caplog):
    settings = AppSettings(ckops_enabled=True, ckops_url=URL, ckops_api_key=KEY)
    with caplog.at_level(logging.DEBUG):
        result = real_create_bridge(settings, **_paths(tmp_path))
    try:
        assert isinstance(result, CkopsBridge)
        assert result.enabled is True
        # Nothing is written until the worker has work.
        assert os.listdir(tmp_path) == []
    finally:
        result.shutdown()  # never started: returns at once
    assert KEY not in caplog.text


def test_create_bridge_bad_config_falls_back_to_null(tmp_path, caplog):
    # Enabled with an empty key: CkopsClient raises; never crash the app.
    settings = AppSettings(ckops_enabled=True, ckops_url=URL, ckops_api_key="")
    with caplog.at_level(logging.DEBUG):
        result = real_create_bridge(settings, **_paths(tmp_path))
    assert isinstance(result, NullBridge)
    assert os.listdir(tmp_path) == []


def test_conftest_patches_create_bridge():
    settings = AppSettings(ckops_enabled=True, ckops_url=URL, ckops_api_key=KEY)
    assert isinstance(ckops_bridge.create_bridge(settings), NullBridge)


# -- status widget text -------------------------------------------------------


@pytest.mark.parametrize(
    "state,pending,expected",
    [
        ("ok", 0, "CK OPS ✓"),
        ("ok", 3, "CK OPS: 3 pending"),
        ("offline", 3, "CK OPS offline (3)"),
        ("offline", 0, "CK OPS offline (0)"),
        ("auth_error", 5, "CK OPS key rejected"),
        ("not_accepted", 2, "CK OPS: event not accepted (2)"),
    ],
)
def test_status_text(state, pending, expected):
    assert status_text(state, pending) == expected


def test_parked_tooltip():
    assert parked_tooltip(0) == "CK OPS: 0 parked events"
    assert parked_tooltip(1) == "CK OPS: 1 parked event"


def test_status_widget_initial_state(qtbot):
    widget = CkopsStatusWidget()
    qtbot.addWidget(widget)
    assert widget.text() == "CK OPS ✓"
    widget.on_state_changed("auth_error")
    assert widget.text() == "CK OPS key rejected"


# -- JobManager hooks ---------------------------------------------------------


class RecordingBridge(NullBridge):
    def __init__(self) -> None:
        self.calls: list[tuple] = []

    def start(self, status_bar=None) -> None:
        self.calls.append(("start", status_bar))

    def on_jobs_scanned(self, jobs) -> None:
        self.calls.append(("scanned", [j.name for j in jobs]))

    def on_job_action(self, action, job) -> None:
        self.calls.append(("action", action, job.name))

    def shutdown(self) -> None:
        self.calls.append(("shutdown",))


@pytest.fixture()
def hooked_window(qtbot, monkeypatch, tmp_path):
    active = [_job("Active CO", mdb=("1.mdb",))]
    recorder = RecordingBridge()
    monkeypatch.setattr(ckops_bridge, "create_bridge", lambda s: recorder)
    monkeypatch.setattr("job_manager.scan_jobs", lambda: list(active))
    monkeypatch.setattr("job_manager.scan_printed_jobs", lambda *a, **k: [])
    monkeypatch.setattr("job_manager._migrate_archive_to_printed", lambda: None)
    monkeypatch.setattr("job_manager.load_settings", lambda: AppSettings())
    monkeypatch.setattr(
        "transfer_history.DEFAULT_HISTORY_DIR", str(tmp_path / "history")
    )
    monkeypatch.setattr("job_manager.QTimer.singleShot", lambda *a, **k: None)
    monkeypatch.setattr("printer_status_widget.list_printers", lambda: [])
    monkeypatch.setattr("job_manager.QMessageBox.information", lambda *a, **k: None)
    monkeypatch.setattr("job_manager.QMessageBox.critical", lambda *a, **k: None)
    monkeypatch.setattr("job_manager._beep", lambda ok: None)

    from job_manager import JobManager

    window = JobManager()
    qtbot.addWidget(window)
    with qtbot.waitSignal(window.jobsRefreshed, timeout=5000):
        pass
    return window, recorder


def test_window_starts_bridge_with_status_bar(hooked_window):
    window, recorder = hooked_window
    assert recorder.calls[0] == ("start", window.statusbar)


def test_window_scan_calls_bridge(hooked_window):
    _, recorder = hooked_window
    assert ("scanned", ["Active CO"]) in recorder.calls


def test_window_operation_success_calls_bridge(hooked_window):
    window, recorder = hooked_window
    job = _job("Active CO")
    window._on_operation_finished(True, "ok", "printed", job)
    window._on_operation_finished(True, "ok", "nc_copied", job)
    window._on_operation_finished(False, "bad", "printed", job)
    actions = [c for c in recorder.calls if c[0] == "action"]
    assert actions == [
        ("action", "printed", "Active CO"),
        ("action", "nc_copied", "Active CO"),
    ]


def test_window_move_to_printed_success_calls_bridge(hooked_window):
    window, recorder = hooked_window
    job = _job("Active CO")
    window._on_move_to_printed_finished(False, "bad", job)
    window._on_move_to_printed_finished(True, "ok", job)
    actions = [c for c in recorder.calls if c[0] == "action"]
    assert actions == [("action", ACTION_MOVED_TO_PRINTED, "Active CO")]


def test_window_close_shuts_bridge_down(hooked_window):
    window, recorder = hooked_window
    window.close()
    assert ("shutdown",) in recorder.calls


# -- co_job_id comes only from digit .mdb stems ----------------------------


def test_files_ready_ignores_copied_mdb(bridge):
    b, worker, _ = bridge
    job = _job("Smith", mdb=("12345 - Copy.mdb", "12345.mdb"))
    b.on_jobs_scanned([job])
    b.on_jobs_scanned([job])
    assert worker.requests[0].co_job_id == "12345"


def test_files_ready_two_job_ids_sends_null(bridge, caplog):
    b, worker, _ = bridge
    job = _job("Smith", mdb=("12345.mdb", "67890.mdb"))
    with caplog.at_level("WARNING", logger="ckops_bridge"):
        b.on_jobs_scanned([job])
        b.on_jobs_scanned([job])
    assert worker.requests[0].co_job_id is None
    assert any("job id" in r.getMessage() for r in caplog.records)


def test_status_widget_shows_parked_count_in_label(qtbot):
    widget = CkopsStatusWidget()
    qtbot.addWidget(widget)
    widget.on_parked_changed(3)
    assert widget.text() == "CK OPS ✓ ⚠ 3 parked"
    widget.on_materials_lost_changed(1)
    assert widget.text() == "CK OPS ✓ ⚠ 3 parked ⚠ materials not sent"
    widget.on_parked_changed(0)
    assert widget.text() == "CK OPS ✓ ⚠ materials not sent"


def test_status_widget_menu_asks_worker_to_resend(qtbot, bridge):
    b, worker, _ = bridge
    bar = QStatusBar()
    qtbot.addWidget(bar)
    b.start(bar)
    menu = b.status_widget.build_menu()
    actions = {a.text(): a for a in menu.actions()}
    actions["Resend parked events"].trigger()
    actions["Resend recent events"].trigger()
    assert worker.resends == ["parked", "recent"]


# -- full outbox: files_ready is sent again by a later scan (review d11974c) --


def test_unkept_files_ready_is_submitted_again_by_next_scan(
    qtbot, tmp_path, monkeypatch, caplog
):
    import json
    import threading

    import ckops_client
    import ckops_outbox
    from ckops_client import SendResult
    from ckops_events import build_event
    from ckops_outbox import Outbox
    from ckops_stages import StageRecord
    from ckops_sync_worker import CkopsSyncWorker

    class RetryClient:
        def send(self, batch):  # keeps every event, so the outbox stays full
            return SendResult(outcome=ckops_client.OUTCOME_RETRY, detail="test")

        def close(self):
            pass

    outbox = Outbox(
        path=str(tmp_path / "outbox.jsonl"),
        parked_path=str(tmp_path / "parked.jsonl"),
        corrupt_path=str(tmp_path / "corrupt.jsonl"),
    )
    filler = build_event("labels_printed", "x/filler", "Filler",
                         occurred_at="2026-12-12T08:00:00+10:00")
    outbox.append(filler)
    used = len(json.dumps(filler, ensure_ascii=False,
                          separators=(",", ":")).encode("utf-8")) + 1
    monkeypatch.setattr(ckops_outbox, "MAX_OUTBOX_BYTES", used + 400)
    monkeypatch.setattr(ckops_outbox, "RESERVED_BYTES", 0)
    material = {"code": "WHMR16", "description": "White HMR", "sheets": 2,
                "thickness_mm": 16, "width_mm": 1830, "length_mm": 3600}
    materials = [{**material, "code": f"C{i:03d}"} for i in range(30)]
    stages = StageRecord(path=str(tmp_path / "stages.json"))
    worker = CkopsSyncWorker(RetryClient(), outbox, stages, base_backoff=3600,
                             materials_fn=lambda paths: (materials, []))
    bridge = CkopsBridge(worker, client=RetryClient())
    forget = bridge._forget_submitted
    seen_threads = []
    bridge._forget_submitted = lambda ref, stage: (
        seen_threads.append(threading.current_thread()), forget(ref, stage))
    job = _job("FR")
    caplog.set_level(logging.WARNING, logger="ckops_sync_worker")
    bridge.start()
    try:
        bridge.on_jobs_scanned([job])
        bridge.on_jobs_scanned([job])  # second identical scan: files_ready
        qtbot.waitUntil(lambda: "next scan tries again" in caplog.text,
                        timeout=3000)
        qtbot.wait(50)  # deliver the worker signal to the GUI thread
        assert all(e["stage"] != "files_ready" for e in outbox.pending())
        assert seen_threads == [threading.main_thread()]

        monkeypatch.setattr(ckops_outbox, "MAX_OUTBOX_BYTES", 10 * 1024 * 1024)
        bridge.on_jobs_scanned([job])

        def queued_with_materials():
            ready = [e for e in outbox.pending() if e["stage"] == "files_ready"]
            return len(ready) == 1 and len(ready[0]["materials"]) == 30

        qtbot.waitUntil(queued_with_materials, timeout=3000)
    finally:
        bridge.shutdown()
