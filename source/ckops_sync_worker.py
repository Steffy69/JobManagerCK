"""Background sync worker that sends CK OPS stage events.

``CkopsSyncWorker`` is a ``QThread``. The GUI thread (via the bridge) only
calls ``submit(StageRequest)``, ``request_resend_parked()``,
``request_resend_recent()`` and ``shutdown()``. Everything else runs on
the worker thread:

1. Drain the intake queue. For ``files_ready`` parse the job's ``.nc``
   files (never on the GUI thread), build the event, append it to the
   outbox, then mark the stage record.
2. Send up to 100 pending events (FIFO) with ``CkopsClient``.
3. Wait on a ``threading.Event`` until the next send is due or new work
   is submitted.

Backoff: 30 s, doubled per failure, capped at 600 s, reset on success.
An auth error (401/403) waits the maximum at once.

The worker talks to the GUI only through the signals below. It
never touches widgets and never takes the main window ``_busy`` lock.

Outbox interface used (``ckops_outbox.Outbox``): ``append(event)``,
``pending(limit)``, ``remove(ids)``, ``park(ids, reason)``, ``count()``,
``parked_count()``, ``note_materials_lost(ref, reason)``,
``materials_lost_count()``, ``refuse(event)``, ``requeue_refused()``,
``refused_count()``, ``unpark_all()``, ``resend_recent()``. Stage record: ``StageRecord.has/mark``.
"""

from __future__ import annotations

import json
import logging
import queue
import threading
import time
from dataclasses import dataclass
from typing import Any, Callable, Optional

from PyQt5.QtCore import QThread, pyqtSignal

import ckops_client
from ckops_outbox import OutboxFull
from ckops_events import (
    STAGE_FILES_READY,
    build_event,
    edge_tape_cap_reason,
    split_valid_materials,
)

logger = logging.getLogger(__name__)

#: First wait after a failed send, in seconds.
BASE_BACKOFF_S = 30.0
#: Longest wait between sends, in seconds.
MAX_BACKOFF_S = 600.0
#: Time budget to drain the intake queue at shutdown, in seconds.
SHUTDOWN_DRAIN_S = 10.0
#: ``QThread.wait`` timeout used by ``shutdown``, in milliseconds.
SHUTDOWN_WAIT_MS = 12000

#: Largest event (UTF-8 JSON) queued with materials. CK OPS refuses a
#: request body over 2 MiB; a bigger event is queued without materials.
MAX_EVENT_BYTES = 1_500_000

#: Read timeouts in a row on one single event with materials before it is
#: sent once without materials (a poison event must not stop all sync).
MAX_SINGLE_TIMEOUTS = 3

#: Values sent on ``stateChanged``.
#: Error reports go to CK OPS at most this often; a heartbeat every HEARTBEAT_S.
DIAG_FLUSH_S = 60.0
HEARTBEAT_S = 1800.0

STATE_OK = "ok"
STATE_OFFLINE = "offline"
STATE_AUTH_ERROR = "auth_error"
#: The server was reached but did not take the event (timeout or error).
STATE_NOT_ACCEPTED = "not_accepted"


@dataclass(frozen=True)
class StageRequest:
    """One stage observation from the GUI thread.

    ``nc_paths`` is only used for ``files_ready``; the worker parses the
    files. ``occurred_at`` is an ISO 8601 string with timezone, taken when
    the GUI saw the stage; ``None`` means "now" on the worker.
    """

    stage: str
    jmck_ref: str
    job_name: str
    co_job_id: Optional[str] = None
    customer: Optional[str] = None
    occurred_at: Optional[str] = None
    nc_paths: tuple = ()


def _default_materials(nc_paths: list) -> tuple:
    """Lazy wrapper so this module imports even before U1 is present."""
    from nc_materials import summarise_job_materials

    return summarise_job_materials(nc_paths)


class CkopsSyncWorker(QThread):
    """Drains stage requests into the outbox and sends the outbox."""

    pendingChanged = pyqtSignal(int)
    parkedChanged = pyqtSignal(int)
    #: Count of jobs sent with fewer material lines than were read.
    materialsLostChanged = pyqtSignal(int)
    #: Count of events kept in the refused file because the outbox is full.
    refusedChanged = pyqtSignal(int)
    stateChanged = pyqtSignal(str)
    #: (jmck_ref, stage) of a request that was not kept (outbox full or a
    #: disk error). The stage is not marked; the bridge may submit it again.
    stageNotKept = pyqtSignal(str, str)

    def __init__(
        self,
        client: Any,
        outbox: Any,
        stages: Any,
        *,
        materials_fn: Optional[Callable[[list], tuple]] = None,
        base_backoff: float = BASE_BACKOFF_S,
        max_backoff: float = MAX_BACKOFF_S,
        drain_budget: float = SHUTDOWN_DRAIN_S,
        clock: Callable[[], float] = time.monotonic,
        parent: Any = None,
        diag: Any = None,
        version: str = "",
    ) -> None:
        super().__init__(parent)
        self._client = client
        self._outbox = outbox
        self._stages = stages
        self._materials_fn = materials_fn or _default_materials
        self._base_backoff = float(base_backoff)
        self._max_backoff = float(max_backoff)
        self._drain_budget = float(drain_budget)
        self._clock = clock
        # Error reports (diag_outbox.DiagOutbox) and heartbeats; None = off.
        self._diag = diag
        self._version = version
        self._next_diag_at = 0.0
        self._next_heartbeat_at = 0.0

        self._intake: "queue.Queue[StageRequest]" = queue.Queue()
        self._wake = threading.Event()
        self._stopping = threading.Event()
        self._resend_parked = threading.Event()
        self._resend_recent = threading.Event()
        # Clock value when stop() was first called; caps the final drain.
        self._stop_requested_at: Optional[float] = None

        # Worker-thread state below; only run() and its helpers touch it.
        self._backoff = self._base_backoff
        self._next_send_at = 0.0
        self._singles_left = 0
        self._last_pending: Optional[int] = None
        self._last_parked: Optional[int] = None
        self._last_materials_lost: Optional[int] = None
        self._last_refused: Optional[int] = None
        self._last_state: Optional[str] = None
        # True after a send cycle failed on outbox I/O: wait the backoff
        # and try again even when count() reports 0.
        self._retry_pending = False
        # (event_id, read timeouts in a row) for the single event in flight.
        self._single_timeouts: tuple[str, int] = ("", 0)

    # ------------------------------------------------------------------
    # GUI-thread API
    # ------------------------------------------------------------------

    def submit(self, request: StageRequest) -> None:
        """Queue one stage request and wake the worker. Never blocks."""
        if not isinstance(request, StageRequest):
            raise TypeError("submit() takes a StageRequest")
        self._intake.put(request)
        self._wake.set()

    def request_resend_parked(self) -> None:
        """Ask the worker to move parked events back to the outbox."""
        self._resend_parked.set()
        self._wake.set()

    def request_resend_recent(self) -> None:
        """Ask the worker to send recently stored events again."""
        self._resend_recent.set()
        self._wake.set()

    def stop(self) -> None:
        """Ask the worker to drain its intake and exit. Does not wait."""
        if self._stop_requested_at is None:
            self._stop_requested_at = self._clock()
        self._stopping.set()
        self.requestInterruption()
        self._wake.set()

    def shutdown(self, timeout_ms: int = SHUTDOWN_WAIT_MS) -> bool:
        """Stop and wait. Returns True when the thread has finished."""
        self.stop()
        if not self.isRunning():
            return True
        return bool(self.wait(timeout_ms))

    # ------------------------------------------------------------------
    # thread body
    # ------------------------------------------------------------------

    def run(self) -> None:  # noqa: D102 - QThread override
        try:
            self._emit_state(STATE_OK)
            self._emit_counts()
            while not self._should_stop():
                self._wake.clear()
                self._drain_intake(deadline=None)
                if self._should_stop():
                    break
                self._handle_resend_requests()
                if self._send_due():
                    self._safe_send_cycle()
                self._diag_cycle()
                if self._should_stop():
                    break
                self._wake.wait(self._wait_timeout())
        except Exception:  # noqa: BLE001 - never kill the app
            logger.exception("CK OPS sync worker crashed")
        finally:
            self._drain_intake(deadline=self._final_drain_deadline())
            left = self._intake.qsize()
            if left:
                logger.warning(
                    "CK OPS shutdown: %d stage request(s) not queued", left
                )

    def _handle_resend_requests(self) -> None:
        """Run the resend actions asked for from the GUI, then send now."""
        actions = (
            (self._resend_parked, "unpark_all", "parked"),
            (self._resend_recent, "resend_recent", "recent"),
        )
        for flag, method, label in actions:
            if not flag.is_set():
                continue
            flag.clear()
            try:
                moved = getattr(self._outbox, method)()
            except Exception:  # noqa: BLE001 - keep the sync thread alive
                logger.exception("CK OPS resend of %s events failed", label)
                continue
            logger.info("CK OPS: %d %s event(s) queued again", moved, label)
            self._backoff = self._base_backoff
            self._next_send_at = self._clock()
            self._emit_counts()

    def _should_stop(self) -> bool:
        return self._stopping.is_set() or self.isInterruptionRequested()

    def _final_drain_deadline(self) -> float:
        """The shutdown drain ends ``drain_budget`` s after stop() was
        called, so it stays inside the ``SHUTDOWN_WAIT_MS`` wait."""
        start = self._stop_requested_at
        if start is None:
            start = self._clock()
        return start + self._drain_budget

    def _send_due(self) -> bool:
        return self._clock() >= self._next_send_at

    def _wait_timeout(self) -> Optional[float]:
        diag_wait = None if self._diag is None else max(0.0, self._next_diag_at - self._clock())
        if not self._retry_pending and self._safe_count("count") <= 0:
            return diag_wait  # nothing to send: sleep until submit(), stop() or the next report
        send_wait = max(0.0, self._next_send_at - self._clock())
        return send_wait if diag_wait is None else min(send_wait, diag_wait)

    # ------------------------------------------------------------------
    # error reports (CK OPS Diagnostics)
    # ------------------------------------------------------------------

    def _diag_cycle(self) -> None:
        """Send queued error reports (max 20) and the heartbeat, at most every
        DIAG_FLUSH_S. Skipped while CK OPS is offline or refuses the key, so
        the reports wait (the queue keeps the newest 50). A failed post drops
        them; it never changes the sync state."""
        if self._diag is None or self._should_stop() or self._clock() < self._next_diag_at:
            return
        self._next_diag_at = self._clock() + DIAG_FLUSH_S
        if self._last_state not in (None, STATE_OK):
            return
        send = getattr(self._client, "send_diagnostics", None)
        if send is None:
            return
        try:
            import diag_outbox

            events = []
            if self._clock() >= self._next_heartbeat_at:
                self._next_heartbeat_at = self._clock() + HEARTBEAT_S
                events.append(diag_outbox.heartbeat_event(self._version, {
                    "pending": self._safe_count("count"),
                    "parked": self._safe_count("parked_count"),
                    "refused": self._safe_count("refused_count"),
                    "materials_lost": self._safe_count("materials_lost_count"),
                }))
            events += self._diag.take(20 - len(events))
            if events:
                send(events)
        except Exception:  # noqa: BLE001 - reports are best effort
            logger.debug("CK OPS diagnostics cycle failed")

    # ------------------------------------------------------------------
    # intake
    # ------------------------------------------------------------------

    def _drain_intake(self, deadline: Optional[float]) -> None:
        """Process queued requests. With ``deadline=None`` (main loop) stop
        as soon as shutdown starts; the final drain takes the rest under
        its own budget. Requests left over are dropped safely: the stages
        are detected again on the next start."""
        while True:
            if deadline is None:
                if self._should_stop():
                    return
            elif self._clock() >= deadline:
                return
            try:
                request = self._intake.get_nowait()
            except queue.Empty:
                return
            try:
                self._process(request)
            except Exception:  # noqa: BLE001 - one bad request must not stop sync
                logger.exception(
                    "CK OPS could not queue %s for %s",
                    request.stage,
                    request.jmck_ref,
                )

    def _process(self, request: StageRequest) -> None:
        ref, stage = request.jmck_ref, request.stage
        if not ref:
            logger.info("CK OPS skip %s: job has no ref", stage)
            return
        if self._stages.has(ref, stage):
            return

        materials = None
        if stage == STAGE_FILES_READY and request.nc_paths:
            materials = self._read_materials(ref, request.nc_paths)

        event, lost_reason = self._build(request, materials)
        if event is None:
            return
        if not self._append(event):
            self.stageNotKept.emit(ref, stage)
            return
        if lost_reason:
            self._note_materials_lost(ref, lost_reason)
        try:
            self._stages.mark(ref, stage)
        except OSError as exc:
            # The event is in the outbox; its id is deterministic, so a
            # repeat after restart is a server-side duplicate.
            logger.warning(
                "CK OPS stage record write failed (%s)", type(exc).__name__
            )
        self._emit_counts()

    def _read_materials(self, ref: str, nc_paths: tuple) -> Optional[list]:
        try:
            materials, warnings = self._materials_fn(list(nc_paths))
        except Exception:  # noqa: BLE001 - send materials null instead
            logger.exception("CK OPS material read failed for %s", ref)
            return None
        for warning in warnings or ():
            logger.warning("CK OPS materials %s: %s", ref, warning)
        return materials

    def _build(
        self, request: StageRequest, materials: Optional[list]
    ) -> tuple[Optional[dict], Optional[str]]:
        """Return (event or None, reason when material lines were lost)."""
        kwargs = {
            "co_job_id": request.co_job_id,
            "customer": request.customer,
            "occurred_at": request.occurred_at,
        }
        lost_reason = None
        if isinstance(materials, list) and materials:
            valid, dropped = split_valid_materials(materials)
            for index in dropped:
                # Index only: line values can hold names from the job files.
                logger.warning(
                    "CK OPS material line materials[%d] of %s failed the "
                    "ingest check; not sent", index, request.jmck_ref,
                )
            if dropped:
                lost_reason = (
                    f"{len(dropped)} of {len(materials)} material lines "
                    "failed the ingest check"
                )
                materials = valid or None
        null_reason = "materials failed the ingest check; sent without materials"
        try:
            event = build_event(
                request.stage,
                request.jmck_ref,
                request.job_name,
                materials=materials,
                **kwargs,
            )
        except ValueError as exc:
            if materials is None:
                logger.warning("CK OPS event dropped: %s", exc)
                return None, None
            logger.warning("CK OPS materials invalid, sending null: %s", exc)
        else:
            over_caps = edge_tape_cap_reason(event["materials"])
            size = len(json.dumps(event, ensure_ascii=False).encode("utf-8"))
            if materials is None or (over_caps is None and size <= MAX_EVENT_BYTES):
                return event, lost_reason
            if over_caps is not None:
                logger.warning(
                    "CK OPS event for %s has %s; sending without materials",
                    request.jmck_ref, over_caps,
                )
                null_reason = f"{over_caps}; sent without materials"
            else:
                logger.warning(
                    "CK OPS event for %s is too large (%d bytes); sending "
                    "without materials", request.jmck_ref, size,
                )
                null_reason = (
                    f"event too large ({size} bytes); sent without materials"
                )
        try:
            return build_event(
                request.stage, request.jmck_ref, request.job_name, **kwargs
            ), null_reason
        except ValueError as exc:
            logger.warning("CK OPS event dropped: %s", exc)
            return None, None

    def _note_materials_lost(self, ref: str, reason: str) -> None:
        try:
            self._outbox.note_materials_lost(ref, reason)
        except Exception:  # noqa: BLE001 - the record is display only
            logger.exception("CK OPS materials-lost record failed for %s", ref)

    def _append(self, event: dict) -> bool:
        """Queue ``event`` (in the refused file when the outbox is full).
        Returns False when it was not kept, so the stage is not marked."""
        try:
            result = self._outbox.append(event)
        except OutboxFull:
            return self._append_full(event)
        except Exception as exc:  # noqa: BLE001 - disk error
            logger.warning(
                "CK OPS outbox append failed for %s (%s)",
                event.get("jmck_ref"),
                exc,
            )
            return False
        if result is False:
            # Same event_id already pending: the stage is queued already.
            logger.debug(
                "CK OPS event already pending for %s", event.get("jmck_ref")
            )
        return True

    def _append_full(self, event: dict) -> bool:
        """Outbox full. ``files_ready`` is not kept: the stage stays unmarked,
        so the next scan sends it again with its materials. Other stages
        are not found again by a scan, so they go to the refused file."""
        ref, stage = event.get("jmck_ref"), event.get("stage")
        if stage == STAGE_FILES_READY:
            logger.warning(
                "CK OPS outbox full; %s for %s not queued, next scan tries again",
                stage, ref,
            )
            return False
        try:
            if self._outbox.refuse(event):
                logger.warning(
                    "CK OPS outbox full; %s for %s kept in the refused file",
                    stage, ref,
                )
                return True
        except Exception:  # noqa: BLE001 - disk error
            logger.exception("CK OPS could not keep %s for %s", stage, ref)
            return False
        logger.error(
            "CK OPS outbox and refused file full; %s for %s not queued",
            stage, ref,
        )
        return False

    # ------------------------------------------------------------------
    # send
    # ------------------------------------------------------------------

    def _safe_send_cycle(self) -> None:
        """Run one send cycle. An outbox I/O error must not end the thread:
        log it, report offline and retry after the backoff."""
        try:
            self._send_cycle()
        except Exception:  # noqa: BLE001 - keep the sync thread alive
            logger.exception("CK OPS send cycle failed")
            self._retry_pending = True
            self._schedule_retry()
            self._emit_state(STATE_OFFLINE)
            return
        self._retry_pending = False

    def _schedule_retry(self) -> None:
        self._next_send_at = self._clock() + self._backoff
        self._backoff = min(self._backoff * 2, self._max_backoff)

    def _send_cycle(self) -> None:
        if self._safe_count("refused_count") > 0:
            self._outbox.requeue_refused()
            self._emit_counts()
        if self._singles_left > 0:
            self._send_singles()
            return
        batch = self._outbox.pending(ckops_client.MAX_BATCH)
        if not batch:
            return
        self._apply(batch, self._send(batch))

    def _send_singles(self) -> None:
        while self._singles_left > 0 and not self._should_stop():
            batch = self._outbox.pending(1)
            if not batch:
                self._singles_left = 0
                return
            self._singles_left -= 1
            result = self._send(batch)
            if not self._apply(batch, result):
                return

    def _send(self, batch: list) -> "ckops_client.SendResult":
        """Send ``batch``. When the server refuses (400/413/422) a single
        event that has materials, or times out on it ``MAX_SINGLE_TIMEOUTS``
        times in a row, send it once more with ``materials`` null, so bad
        material data cannot keep the stage from CK OPS. A connection error
        never does this. The outbox keeps the original event until the
        result is applied."""
        result = self._send_raw(batch)
        if len(batch) != 1 or batch[0].get("materials") is None:
            return result
        event_id = str(batch[0].get("event_id"))
        if result.outcome == ckops_client.OUTCOME_TIMEOUT:
            last_id, count = self._single_timeouts
            count = count + 1 if last_id == event_id else 1
            self._single_timeouts = (event_id, count)
            if count < MAX_SINGLE_TIMEOUTS:
                return result
            reason = f"CK OPS timed out {count} times on the materials"
        elif result.outcome == ckops_client.OUTCOME_REJECTED:
            reason = f"CK OPS refused the materials ({result.detail})"
        else:
            self._single_timeouts = ("", 0)
            return result
        self._single_timeouts = ("", 0)
        logger.warning(
            "%s for %s; sending without materials", reason, batch[0].get("jmck_ref")
        )
        result = self._send_raw([{**batch[0], "materials": None}])
        # Only "applied" is a loss: "duplicate" means the server already
        # had the event, possibly with its materials.
        if (
            result.outcome == ckops_client.OUTCOME_OK
            and event_id in result.applied_ids
        ):
            self._note_materials_lost(
                str(batch[0].get("jmck_ref")), f"{reason}; sent without materials"
            )
        return result

    def _send_raw(self, batch: list) -> "ckops_client.SendResult":
        try:
            return self._client.send(batch)
        except Exception:  # noqa: BLE001 - client bug must not kill sync
            logger.exception("CK OPS client raised")
            return ckops_client.SendResult(
                outcome=ckops_client.OUTCOME_RETRY, detail="client error"
            )

    def _apply(self, batch: list, result: "ckops_client.SendResult") -> bool:
        """Update the outbox and the send timing for one result.

        Returns True only when the batch was fully resolved (OK or
        REJECTED and no batch event left pending), so the next send may
        start at once."""
        self._update_outbox(batch, result)
        outcome = result.outcome
        now = self._clock()
        resolved = False
        if outcome in (ckops_client.OUTCOME_OK, ckops_client.OUTCOME_REJECTED):
            left = self._still_pending(batch)
            if not left:
                resolved = True
                self._backoff = self._base_backoff
                self._next_send_at = now
                self._emit_state(STATE_OK)
            else:
                # Partial success (missing result id, unknown status, or a
                # failed remove/park): keep the events, but back off so the
                # same batch is not re-sent in a tight loop.
                logger.warning(
                    "CK OPS %d of %d event(s) still pending after send; retry later",
                    len(left),
                    len(batch),
                )
                self._schedule_retry()
                self._emit_state(
                    STATE_OK if len(left) < len(batch) else STATE_OFFLINE
                )
        elif outcome == ckops_client.OUTCOME_SPLIT or (
            len(batch) > 1 and self._server_failed(result)
        ):
            # A timeout or 5xx on a batch may come from one bad event:
            # send one by one so the others still go through.
            self._singles_left = len(batch)
            self._next_send_at = now
        elif outcome == ckops_client.OUTCOME_AUTH_ERROR:
            self._backoff = self._max_backoff
            self._next_send_at = now + self._max_backoff
            self._emit_state(STATE_AUTH_ERROR)
        else:
            self._schedule_retry()
            reached = (
                outcome == ckops_client.OUTCOME_TIMEOUT
                or result.status_code is not None
            )
            self._emit_state(STATE_NOT_ACCEPTED if reached else STATE_OFFLINE)
        self._emit_counts()
        return resolved

    @staticmethod
    def _server_failed(result: "ckops_client.SendResult") -> bool:
        """True for a read timeout or a 5xx answer (not a connection error)."""
        if result.outcome == ckops_client.OUTCOME_TIMEOUT:
            return True
        status = result.status_code
        return (
            result.outcome == ckops_client.OUTCOME_RETRY
            and status is not None
            and status >= 500
        )

    def _still_pending(self, batch: list) -> set:
        """Batch event ids that are still in the outbox. The batch was the
        FIFO head, so it is enough to look at the first ``len(batch)``
        pending events. A read error counts as "all still pending"."""
        batch_ids = {str(e.get("event_id")) for e in batch}
        try:
            head = self._outbox.pending(len(batch))
        except Exception:  # noqa: BLE001 - treat as unresolved, back off
            logger.exception("CK OPS outbox read failed after send")
            return batch_ids
        return batch_ids & {str(e.get("event_id")) for e in head}

    def _update_outbox(self, batch: list, result: "ckops_client.SendResult") -> None:
        batch_ids = {str(e.get("event_id")) for e in batch}
        by_reason: dict = {}
        for event_id, detail in result.parked:
            if event_id in batch_ids:
                by_reason.setdefault(detail, []).append(event_id)
        for reason, ids in by_reason.items():
            try:
                self._outbox.park(ids, reason)
            except Exception:  # noqa: BLE001 - retry next cycle
                logger.exception("CK OPS outbox park failed")
        if result.remove_ids:
            try:
                self._outbox.remove(result.remove_ids)
            except Exception:  # noqa: BLE001 - resend gives "duplicate"
                logger.exception("CK OPS outbox remove failed")

    # ------------------------------------------------------------------
    # signals
    # ------------------------------------------------------------------

    def _safe_count(self, name: str) -> int:
        try:
            return int(getattr(self._outbox, name)())
        except Exception:  # noqa: BLE001 - counts are display only
            logger.debug("CK OPS outbox %s failed", name)
            return 0

    def _emit_counts(self) -> None:
        pending = self._safe_count("count")
        if pending != self._last_pending:
            self._last_pending = pending
            self.pendingChanged.emit(pending)
        parked = self._safe_count("parked_count")
        if parked != self._last_parked:
            self._last_parked = parked
            self.parkedChanged.emit(parked)
        lost = self._safe_count("materials_lost_count")
        if lost != self._last_materials_lost:
            self._last_materials_lost = lost
            self.materialsLostChanged.emit(lost)
        refused = self._safe_count("refused_count")
        if refused != self._last_refused:
            self._last_refused = refused
            self.refusedChanged.emit(refused)

    def _emit_state(self, state: str) -> None:
        if state != self._last_state:
            self._last_state = state
            self.stateChanged.emit(state)
