"""GUI-side bridge between the JobManager window and the CK OPS sync worker.

The main window calls four methods and nothing else:

- ``start(status_bar)`` once in ``__init__``;
- ``on_jobs_scanned(active_jobs)`` after each applied scan;
- ``on_job_action(action, job)`` after a successful print, USB copy or
  move to Printed;
- ``shutdown()`` from ``closeEvent``.

``create_bridge(settings)`` returns a ``NullBridge`` when CK OPS is off,
so the window code has no ``if enabled`` branches. ``NullBridge`` creates
no file, thread or widget.

Rules for this module (it runs on the GUI thread):

- no network call, no ``.nc`` parsing and no outbox I/O here; the worker
  does that. Each method only builds ``StageRequest`` objects and calls
  ``worker.submit`` (a queue put);
- never touch the window ``_busy`` flag or the action buttons;
- never raise into the window: every public method catches and logs;
- never log the API key.

Join key: ``jmck_ref`` is always built from the ACTIVE job path. A printed
job lives flat in ``S:\\Jobs\\Printed\\<name>``, so its own path gives a
different ref. For a printed job the bridge uses the ref seen for that
name in an earlier scan, else ``<active folder for its type>/<name>``.
"""

from __future__ import annotations

import logging
import ntpath
from datetime import datetime, timezone
from typing import Any, Callable, Iterable, Optional

from ckops_events import (
    JOBS_ROOT,
    STAGE_FILES_ON_USB,
    STAGE_FILES_READY,
    STAGE_LABELS_PRINTED,
    compute_jmck_ref,
)
from ckops_sync_worker import StageRequest
from job_types import JobType, extract_job_id

logger = logging.getLogger(__name__)

#: Workers that did not stop inside the shutdown wait. They stay referenced
#: (and their C++ object is handed to Qt) so interpreter teardown never
#: destroys a running ``QThread``, which aborts the process.
_UNSTOPPED_WORKERS: list = []


def _keep_running_worker(worker: Any) -> None:
    """Keep a still-running worker alive until the process exits."""
    _UNSTOPPED_WORKERS.append(worker)
    try:
        from PyQt5 import sip

        sip.transferto(worker, None)
    except Exception:  # noqa: BLE001 - not a sip object (tests) or no sip
        logger.debug("CK OPS could not hand the worker to Qt")


#: ``history_action`` values that ``JobManager._on_operation_finished`` uses.
ACTION_PRINTED = "printed"
ACTION_NC_COPIED = "nc_copied"
ACTION_TRANSFERRED = "transferred"
#: Action used by ``JobManager._on_move_to_printed_finished``.
ACTION_MOVED_TO_PRINTED = "moved_to_printed"

#: Active source folder (under ``S:\\Jobs``) for each job type.
ACTIVE_FOLDER_BY_TYPE = {
    JobType.CABINETRY_ONLINE: "Cabinetry Online",
    JobType.CUSTOM_DESIGN: "Custom Design",
}


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class NullBridge:
    """Bridge used when CK OPS is off. Every method does nothing."""

    enabled = False

    def start(self, status_bar: Any = None) -> None:
        return None

    def on_jobs_scanned(self, jobs: Iterable[Any]) -> None:
        return None

    def on_job_action(self, action: str, job: Any) -> None:
        return None

    def shutdown(self) -> None:
        return None


class CkopsBridge:
    """Turns window events into ``StageRequest`` objects for the worker."""

    enabled = True

    def __init__(
        self,
        worker: Any,
        *,
        client: Any = None,
        jobs_root: str = JOBS_ROOT,
        now_fn: Callable[[], str] = _now_iso,
        widget_factory: Optional[Callable[[Any], Any]] = None,
    ) -> None:
        self._worker = worker
        self._client = client
        self._jobs_root = jobs_root
        self._now = now_fn
        self._widget_factory = widget_factory
        self._widget: Any = None
        # (ref, stage) pairs already handed to the worker this session.
        # The worker checks the persistent stage record, so a restart
        # resubmits once and the worker skips what is already recorded.
        self._submitted: set[tuple[str, str]] = set()
        # ref -> lower-case .nc path set from the previous scan.
        self._last_nc: dict[str, frozenset] = {}
        # lower-case job name -> active ref seen in a scan.
        self._active_refs: dict[str, str] = {}
        # Paths already logged as "no ref" (log once, not every 5 s).
        self._no_ref_logged: set[str] = set()
        self._shut_down = False

    # ------------------------------------------------------------------
    # lifecycle
    # ------------------------------------------------------------------

    def start(self, status_bar: Any = None) -> None:
        """Install the status label (if a status bar is given), then start
        the worker. The label is connected first so it gets the first
        state and counts."""
        try:
            self._worker.stageNotKept.connect(self._forget_submitted)
            if status_bar is not None:
                self._install_widget(status_bar)
            self._worker.start()
        except Exception:  # noqa: BLE001 - CK OPS must never stop the app
            logger.exception("CK OPS bridge could not start")

    def _forget_submitted(self, ref: str, stage: str) -> None:
        """The worker did not keep this request: let a later scan or action
        submit it again. Connected in ``start()`` on the GUI thread, so the
        signal from the worker thread is delivered here (queued)."""
        self._submitted.discard((ref, stage))

    def _install_widget(self, status_bar: Any) -> None:
        factory = self._widget_factory
        if factory is None:
            from ckops_status_widget import CkopsStatusWidget

            factory = CkopsStatusWidget
        widget = factory(status_bar)
        self._worker.pendingChanged.connect(widget.on_pending_changed)
        self._worker.parkedChanged.connect(widget.on_parked_changed)
        self._worker.materialsLostChanged.connect(widget.on_materials_lost_changed)
        self._worker.refusedChanged.connect(widget.on_refused_changed)
        self._worker.stateChanged.connect(widget.on_state_changed)
        widget.resendParkedRequested.connect(self._worker.request_resend_parked)
        widget.resendRecentRequested.connect(self._worker.request_resend_recent)
        status_bar.addPermanentWidget(widget)
        self._widget = widget

    @property
    def status_widget(self) -> Any:
        return self._widget

    def shutdown(self) -> None:
        """Stop the worker (drain up to 10 s, wait up to 12 s). Idempotent."""
        if self._shut_down:
            return
        self._shut_down = True
        try:
            if not self._worker.shutdown():
                logger.error("CK OPS sync worker did not stop in time")
                _keep_running_worker(self._worker)
        except Exception:  # noqa: BLE001
            logger.exception("CK OPS sync worker shutdown failed")
        if self._client is not None:
            try:
                self._client.close()
            except Exception:  # noqa: BLE001
                logger.exception("CK OPS client close failed")

    # ------------------------------------------------------------------
    # window events
    # ------------------------------------------------------------------

    def on_jobs_scanned(self, jobs: Iterable[Any]) -> None:
        """files_ready rule: active job, at least one .nc, a ref, and the
        same .nc + .ljd set on two scans in a row."""
        if self._shut_down:
            return
        try:
            self._scan(jobs)
        except Exception:  # noqa: BLE001 - never break the scan slot
            logger.exception("CK OPS scan hook failed")

    def on_job_action(self, action: str, job: Any) -> None:
        """Map a successful window action to a stage and submit it."""
        if self._shut_down:
            return
        try:
            stage = self._stage_for_action(action, job)
            if stage is None:
                return
            ref = self._ref_for_action(job)
            if ref is None:
                self._log_no_ref(stage, getattr(job, "path", ""))
                return
            self._submit(stage, ref, job, occurred_at=self._now())
        except Exception:  # noqa: BLE001 - never break the window callback
            logger.exception("CK OPS action hook failed for %s", action)

    # ------------------------------------------------------------------
    # internals
    # ------------------------------------------------------------------

    def _scan(self, jobs: Iterable[Any]) -> None:
        current: dict[str, frozenset] = {}
        for job in jobs:
            if getattr(job, "is_printed", False):
                continue
            ref = compute_jmck_ref(job.path, self._jobs_root)
            if ref is None:
                self._log_no_ref(STAGE_FILES_READY, job.path)
                continue
            self._active_refs[job.name.lower()] = ref
            nc_files = tuple(job.files.nc_files)
            if not nc_files:
                continue
            # .ljd names too: CabMaster / the S: copy can add them after the .nc files.
            ljd_files = tuple(job.files.ljd_files)
            nc_set = frozenset(p.lower() for p in nc_files + ljd_files)
            current[ref] = nc_set
            if self._last_nc.get(ref) == nc_set:
                self._submit(STAGE_FILES_READY, ref, job, nc_paths=nc_files)
        self._last_nc = current

    @staticmethod
    def _stage_for_action(action: str, job: Any) -> Optional[str]:
        if action == ACTION_PRINTED:
            return STAGE_LABELS_PRINTED
        if action == ACTION_NC_COPIED:
            return STAGE_FILES_ON_USB
        if action == ACTION_MOVED_TO_PRINTED:
            # D2: CO labels are printed in NestLabel, outside this app.
            # "Move to Printed" is the only signal that they were printed.
            if getattr(job, "job_type", None) == JobType.CABINETRY_ONLINE:
                return STAGE_LABELS_PRINTED
        return None

    def _ref_for_action(self, job: Any) -> Optional[str]:
        if not getattr(job, "is_printed", False):
            return compute_jmck_ref(job.path, self._jobs_root)
        known = self._active_refs.get(job.name.lower())
        if known is not None:
            return known
        folder = ACTIVE_FOLDER_BY_TYPE.get(getattr(job, "job_type", None))
        if folder is None:
            return None
        return compute_jmck_ref(
            ntpath.join(self._jobs_root, folder, job.name), self._jobs_root
        )

    def _submit(
        self,
        stage: str,
        ref: str,
        job: Any,
        *,
        nc_paths: tuple = (),
        occurred_at: Optional[str] = None,
    ) -> None:
        key = (ref, stage)
        if key in self._submitted:
            return
        co_job_id = None
        if getattr(job, "job_type", None) == JobType.CABINETRY_ONLINE:
            co_job_id = extract_job_id(job.files)
            if co_job_id is None and job.files.mdb_files:
                logger.warning(
                    "CK OPS %s for %s: no single CO job id in the .mdb names; "
                    "sending without it", stage, ref,
                )
        request = StageRequest(
            stage=stage,
            jmck_ref=ref,
            job_name=job.name,
            co_job_id=co_job_id,
            customer=None,
            occurred_at=occurred_at,
            nc_paths=tuple(nc_paths),
        )
        self._worker.submit(request)
        self._submitted.add(key)
        logger.info("CK OPS queued %s for %s", stage, ref)

    def _log_no_ref(self, stage: str, path: str) -> None:
        if path in self._no_ref_logged:
            return
        self._no_ref_logged.add(path)
        logger.info(
            "CK OPS skip %s: %s is outside %s", stage, path, self._jobs_root
        )


def create_bridge(
    settings: Any,
    *,
    outbox_path: Optional[str] = None,
    parked_path: Optional[str] = None,
    corrupt_path: Optional[str] = None,
    stages_path: Optional[str] = None,
    session: Any = None,
) -> Any:
    """Return a ``CkopsBridge`` when CK OPS is enabled, else ``NullBridge``.

    The worker is created but not started; ``bridge.start()`` starts it.
    Any construction error gives a ``NullBridge`` (logged by type only, so
    the key cannot leak). File paths can be injected for tests.
    """
    if not getattr(settings, "ckops_enabled", False):
        return NullBridge()
    try:
        from ckops_client import CkopsClient
        from ckops_outbox import Outbox
        from ckops_stages import StageRecord
        from ckops_sync_worker import CkopsSyncWorker

        import diag_outbox
        from updater import CURRENT_VERSION

        client = CkopsClient(
            settings.ckops_url, settings.ckops_api_key, session=session,
            client_version=CURRENT_VERSION,
        )
        outbox = Outbox(
            path=outbox_path, parked_path=parked_path, corrupt_path=corrupt_path
        )
        stages = StageRecord(path=stages_path)
        worker = CkopsSyncWorker(client, outbox, stages, diag=diag_outbox.default_outbox(),
                                 version=CURRENT_VERSION)
    except Exception as exc:  # noqa: BLE001 - run without CK OPS
        logger.error(
            "CK OPS client could not start (%s); running without it",
            type(exc).__name__,
        )
        return NullBridge()
    logger.info("CK OPS client enabled: %s", client.endpoint)
    return CkopsBridge(worker, client=client)
