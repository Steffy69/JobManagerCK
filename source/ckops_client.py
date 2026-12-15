"""HTTP client for the CK OPS ingest endpoint.

``CkopsClient.send(events)`` posts one batch of stage events to
``POST {url}/api/ingest/jobmanagerck/events`` and turns the response into a
``SendResult``. The result says which events the outbox must remove, which
it must park, and what the sync worker must do next. The client never
touches the outbox itself and never retries: the worker owns both.

Response handling (frozen contract, see the Phase E build plan):

=========================  ===============================================
Response                   Result
=========================  ===============================================
200 ``applied/duplicate``  remove the event
200 ``rejected``           park the event with the server ``detail``
200 ``rejected`` budget    batch>1: keep it, outcome ``split``;
                           single: park it, outcome ``rejected``
200, event id missing      keep the event (sent again next cycle)
401 / 403                  keep all, outcome ``auth_error``
400 / 413 / 422, batch>1   keep all, outcome ``split`` (singles next cycle)
400 / 413 / 422, single    park the event, outcome ``rejected``
3xx (never followed)       keep all, outcome ``retry``
read timeout               keep all, outcome ``timeout`` (server reached)
408 / 429 / 5xx / network  keep all, outcome ``retry``
=========================  ===============================================

Security: the API key is sent only in the ``X-CKOPS-Key`` header. It is
never logged, and request headers are never logged. Redirects are never
followed, so the key cannot be re-sent to another host. The answer is
untrusted: at most ``MAX_ANSWER_BYTES`` are read, and server text goes
through ``safe_text`` before it is logged or parked.

This runs on the sync worker thread only, never on the GUI thread.
"""

from __future__ import annotations

import json
import logging
import threading
import unicodedata
import uuid
from dataclasses import dataclass
from typing import Any, Optional, Sequence

logger = logging.getLogger(__name__)

#: Path of the ingest endpoint, appended to the configured base URL.
INGEST_PATH = "/api/ingest/jobmanagerck/events"
#: Error reports and heartbeats for the CK OPS Diagnostics screen.
DIAG_PATH = "/api/ingest/jobmanagerck/diagnostics"
#: A new id per request; CK OPS logs it, so a failure here and there match.
REQUEST_ID_HEADER = "X-Request-ID"
#: ``(connect, read)`` timeout for a diagnostics post; it is dropped on any failure.
DIAG_TIMEOUT = (5, 10)
#: Largest diagnostics batch the server accepts.
MAX_DIAG_BATCH = 20

#: Header that carries the API key.
API_KEY_HEADER = "X-CKOPS-Key"
#: CK OPS logs each client version once (its bind-change gate). Holds no secret.
CLIENT_VERSION_HEADER = "X-Client-Version"

#: ``(connect, read)`` timeout in seconds for every request. Real 1.4 MB
#: single events took up to 9 s on CK OPS.
REQUEST_TIMEOUT = (5, 30)

#: Largest answer body read; a bigger answer is a retry, never parsed.
MAX_ANSWER_BYTES = 1024 * 1024
#: Time budget to read the answer body, in seconds. At the deadline a timer
#: shuts the socket down, so a server that sends a byte now and then cannot
#: hold the worker longer than this.
ANSWER_DEADLINE_S = 30.0
#: Longest server text kept for the log and the parked file.
MAX_DETAIL_CHARS = 200
_HIDDEN_CATEGORIES = frozenset({"Cc", "Cf", "Zl", "Zp"})

#: Largest batch the server accepts.
MAX_BATCH = 100

#: Outcome values in ``SendResult.outcome``.
OUTCOME_OK = "ok"
OUTCOME_AUTH_ERROR = "auth_error"
OUTCOME_SPLIT = "split"
OUTCOME_REJECTED = "rejected"
OUTCOME_RETRY = "retry"
#: The server took the request but did not answer in time.
OUTCOME_TIMEOUT = "timeout"

#: Server ``detail`` when a batch adds more new materials than the server
#: allows (``DETAIL_TOO_MANY_MATERIALS`` in CK OPS ``api/ingest.py``). The
#: event is fine on its own, so it is sent again alone, not parked.
DETAIL_BATCH_BUDGET = "too many new materials in one batch"

_REMOVE_STATUSES = frozenset({"applied", "duplicate"})
_PARK_STATUS = "rejected"
_AUTH_CODES = frozenset({401, 403})
_BAD_REQUEST_CODES = frozenset({400, 413, 422})


@dataclass(frozen=True)
class SendResult:
    """Outcome of one ``CkopsClient.send`` call.

    ``remove_ids``
        Event ids the server stored (``applied`` or ``duplicate``). The
        outbox removes them.
    ``applied_ids``
        The part of ``remove_ids`` that the server stored with this request
        (``applied``). A ``duplicate`` was stored by an earlier request.
    ``parked``
        ``(event_id, detail)`` pairs the outbox moves to the parked file.
    ``outcome``
        One of ``ok``, ``auth_error``, ``split``, ``rejected``, ``retry``,
        ``timeout``.
        Every event not in ``remove_ids`` or ``parked`` stays in the outbox.
    ``status_code``
        HTTP status, or ``None`` for a network error.
    ``detail``
        Short reason for the log and the UI. Never contains the API key.
    """

    outcome: str
    remove_ids: frozenset = frozenset()
    applied_ids: frozenset = frozenset()
    parked: tuple = ()
    status_code: Optional[int] = None
    detail: str = ""

    @property
    def is_success(self) -> bool:
        """True when the server answered 200 with a readable body."""
        return self.outcome == OUTCOME_OK


def safe_text(value: Any) -> str:
    """Server text as one line of at most ``MAX_DETAIL_CHARS`` characters,
    with control, format and line/paragraph separator characters removed."""
    text = str(value)[: MAX_DETAIL_CHARS * 20]
    cleaned = "".join(
        " " if unicodedata.category(ch) in _HIDDEN_CATEGORIES else ch
        for ch in text
    )
    return " ".join(cleaned.split())[:MAX_DETAIL_CHARS]


def _abort_read(response: Any) -> None:
    """Stop a blocked body read from another thread. ``shutdown()`` is the
    urllib3 (2.3+, pinned in requirements.txt) call that wakes a thread
    blocked in ``recv``. Without it nothing is done here: a cross-thread
    ``close()`` is not safe, so the read timeout ends the read."""
    shutdown = getattr(getattr(response, "raw", None), "shutdown", None)
    if not callable(shutdown):
        logger.warning("CK OPS answer deadline: urllib3 has no shutdown()")
        return
    try:
        shutdown()
    except Exception:  # noqa: BLE001 - the read timeout then ends the read
        logger.debug("CK OPS answer abort failed", exc_info=False)


def _read_capped(response: Any) -> Optional[bytes]:
    """Body bytes, or None when it is over ``MAX_ANSWER_BYTES`` or takes
    longer than ``ANSWER_DEADLINE_S``."""
    expired = threading.Event()

    def expire() -> None:
        expired.set()
        _abort_read(response)

    timer = threading.Timer(ANSWER_DEADLINE_S, expire)
    timer.daemon = True
    timer.start()
    chunks: list = []
    total = 0
    try:
        for chunk in response.iter_content(chunk_size=64 * 1024):
            total += len(chunk)
            if total > MAX_ANSWER_BYTES or expired.is_set():
                return None
            chunks.append(chunk)
    except Exception:
        if expired.is_set():
            return None
        raise
    finally:
        # The timer can fire just before cancel(); ``expired`` then gives a
        # retry for a full answer, which is safe (the server is idempotent).
        timer.cancel()
    # A shut-down socket can end the read early without an error.
    return None if expired.is_set() else b"".join(chunks)


def _is_read_timeout(exc: BaseException) -> bool:
    """True when the server took the request but did not answer in time."""
    import requests

    return isinstance(exc, requests.exceptions.ReadTimeout)


def _event_ids(events: Sequence[dict]) -> tuple:
    return tuple(str(e.get("event_id", "")) for e in events)


class CkopsClient:
    """Posts event batches to CK OPS.

    ``session`` is injectable for tests. It must have a ``post(url, json=,
    headers=, timeout=, allow_redirects=, stream=)`` method that returns an
    object with ``status_code``, ``iter_content(chunk_size)`` and ``close()``. When it is ``None`` a
    ``requests.Session`` is created on first use (``requests`` is imported
    lazily so module import stays cheap in the frozen exe).
    """

    def __init__(self, url: str, key: str, session: Any = None, client_version: str = "") -> None:
        if not url:
            raise ValueError("CK OPS url is empty")
        if not key:
            raise ValueError("CK OPS api key is empty")
        self._endpoint = url.rstrip("/") + INGEST_PATH
        self._diag_endpoint = url.rstrip("/") + DIAG_PATH
        self._key = key
        self._session = session
        self._client_version = client_version

    def __repr__(self) -> str:  # never show the key
        return f"CkopsClient(endpoint={self._endpoint!r})"

    @property
    def endpoint(self) -> str:
        """Full ingest URL (contains no secret)."""
        return self._endpoint

    def _get_session(self) -> Any:
        if self._session is None:
            import requests

            self._session = requests.Session()
        return self._session

    def close(self) -> None:
        """Close the underlying session if it supports it."""
        session = self._session
        if session is not None and hasattr(session, "close"):
            try:
                session.close()
            except Exception:  # noqa: BLE001 - close must never raise
                logger.debug("CK OPS session close failed", exc_info=False)

    # ------------------------------------------------------------------
    # send
    # ------------------------------------------------------------------

    def send(self, events: Sequence[dict]) -> SendResult:
        """Post ``events`` (1..100) and classify the response."""
        batch = list(events)
        if not batch:
            return SendResult(outcome=OUTCOME_OK, detail="empty batch")
        if len(batch) > MAX_BATCH:
            raise ValueError(f"batch too large: {len(batch)} > {MAX_BATCH}")

        request_id = uuid.uuid4().hex
        try:
            response = self._get_session().post(
                self._endpoint,
                json={"events": batch},
                headers=self._headers(request_id),
                timeout=REQUEST_TIMEOUT,
                allow_redirects=False,
                stream=True,
            )
            try:
                status = getattr(response, "status_code", None)
                body = _read_capped(response) if status == 200 else b""
            finally:
                response.close()
        except Exception as exc:  # noqa: BLE001 - any transport error = retry
            # Log the exception type only: some transport errors repeat the
            # request, and the request carries the key in a header.
            logger.warning(
                "CK OPS send failed (network): %s", type(exc).__name__
            )
            return SendResult(
                outcome=OUTCOME_TIMEOUT if _is_read_timeout(exc) else OUTCOME_RETRY,
                detail=f"network: {type(exc).__name__}",
            )

        if status == 200:
            if body is None:
                logger.warning("CK OPS answer too large or too slow; not read")
                return SendResult(
                    outcome=OUTCOME_RETRY, status_code=200,
                    detail="answer too large",
                )
            return self._classify_ok(batch, body)
        # The ref finds the server's own log line on the CK OPS Diagnostics screen.
        logger.info("CK OPS answered HTTP %s (Error ref %s)", status, request_id[:8])
        return self._classify_error(batch, status)

    def _headers(self, request_id: str) -> dict:
        return {
            API_KEY_HEADER: self._key,
            REQUEST_ID_HEADER: request_id,
            **({CLIENT_VERSION_HEADER: f"jobmanagerck/{self._client_version}"} if self._client_version else {}),
        }

    def send_diagnostics(self, events: Sequence[dict]) -> bool:
        """Post up to ``MAX_DIAG_BATCH`` error reports. True when CK OPS took
        them. Any failure (also 404 from an older CK OPS) drops them: no retry,
        and only a DEBUG line, so a report never makes another report."""
        batch = list(events)[:MAX_DIAG_BATCH]
        if not batch:
            return True
        try:
            response = self._get_session().post(
                self._diag_endpoint,
                json={"events": batch},
                headers=self._headers(uuid.uuid4().hex),
                timeout=DIAG_TIMEOUT,
                allow_redirects=False,
                stream=True,
            )
            try:
                return getattr(response, "status_code", None) == 200
            finally:
                response.close()
        except Exception as exc:  # noqa: BLE001 - reports are best effort
            logger.debug("CK OPS diagnostics not sent: %s", type(exc).__name__)
            return False

    # ------------------------------------------------------------------
    # classification
    # ------------------------------------------------------------------

    def _classify_ok(self, batch: list, raw: bytes) -> SendResult:
        try:
            body = json.loads(raw)
        except (ValueError, json.JSONDecodeError):
            logger.warning("CK OPS answered 200 with a body that is not JSON")
            return SendResult(
                outcome=OUTCOME_RETRY, status_code=200, detail="bad body"
            )

        results = body.get("results") if isinstance(body, dict) else None
        if not isinstance(results, list):
            logger.warning("CK OPS answered 200 without a results list")
            return SendResult(
                outcome=OUTCOME_RETRY, status_code=200, detail="no results"
            )

        sent_ids = set(_event_ids(batch))
        remove: set = set()
        applied: set = set()
        parked: list = []
        over_budget: list = []
        for item in results:
            if not isinstance(item, dict):
                continue
            event_id = str(item.get("event_id", ""))
            if event_id not in sent_ids:
                continue
            status = item.get("status")
            if status in _REMOVE_STATUSES:
                remove.add(event_id)
                if status == "applied":
                    applied.add(event_id)
            elif status == _PARK_STATUS:
                detail = safe_text(item.get("detail") or "rejected") or "rejected"
                if detail == DETAIL_BATCH_BUDGET and len(batch) > 1:
                    over_budget.append(event_id)
                    continue
                parked.append((event_id, detail))
                logger.warning(
                    "CK OPS rejected event %s: %s", event_id, detail
                )
            else:
                logger.warning(
                    "CK OPS returned unknown status %s for event %s",
                    safe_text(repr(status)),
                    event_id,
                )

        if over_budget:
            logger.warning(
                "CK OPS batch budget for new materials used up; "
                "%d event(s) kept and sent one by one next cycle",
                len(over_budget),
            )
            return SendResult(
                outcome=OUTCOME_SPLIT,
                remove_ids=frozenset(remove),
                applied_ids=frozenset(applied),
                parked=tuple(parked),
                status_code=200,
                detail=DETAIL_BATCH_BUDGET,
            )
        if len(batch) == 1 and parked and parked[0][1] == DETAIL_BATCH_BUDGET:
            # Over the budget alone: the worker resends it without materials.
            return SendResult(
                outcome=OUTCOME_REJECTED,
                parked=tuple(parked),
                status_code=200,
                detail=DETAIL_BATCH_BUDGET,
            )
        parked_ids = {p[0] for p in parked}
        missing = sent_ids - remove - parked_ids
        if missing:
            logger.warning(
                "CK OPS result missing for %d event(s); kept for retry",
                len(missing),
            )
        return SendResult(
            outcome=OUTCOME_OK,
            remove_ids=frozenset(remove),
            applied_ids=frozenset(applied),
            parked=tuple(parked),
            status_code=200,
            detail=f"{len(remove)} stored, {len(parked)} rejected",
        )

    def _classify_error(self, batch: list, status: Optional[int]) -> SendResult:
        if status in _AUTH_CODES:
            logger.warning("CK OPS key rejected (HTTP %s)", status)
            return SendResult(
                outcome=OUTCOME_AUTH_ERROR,
                status_code=status,
                detail=f"HTTP {status}",
            )

        if status in _BAD_REQUEST_CODES:
            if len(batch) > 1:
                logger.warning(
                    "CK OPS refused a batch of %d (HTTP %s); "
                    "sending one by one next cycle",
                    len(batch),
                    status,
                )
                return SendResult(
                    outcome=OUTCOME_SPLIT,
                    status_code=status,
                    detail=f"HTTP {status}",
                )
            event_id = _event_ids(batch)[0]
            detail = f"HTTP {status}"
            logger.warning("CK OPS refused event %s (%s); parked", event_id, detail)
            return SendResult(
                outcome=OUTCOME_REJECTED,
                parked=((event_id, detail),),
                status_code=status,
                detail=detail,
            )

        if status is not None and 300 <= status < 400:
            # Location is not logged: it may point at an attacker's host.
            logger.warning(
                "CK OPS answered a redirect (HTTP %s); not followed. "
                "Check the CK OPS URL in Settings",
                status,
            )
            return SendResult(
                outcome=OUTCOME_RETRY,
                status_code=status,
                detail=f"HTTP {status} redirect",
            )

        # 408, 429, 5xx and anything unexpected: keep and back off.
        logger.warning("CK OPS send failed (HTTP %s); will retry", status)
        return SendResult(
            outcome=OUTCOME_RETRY, status_code=status, detail=f"HTTP {status}"
        )
