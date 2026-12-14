"""Durable FIFO outbox of CK OPS events (JSON Lines).

Files (default dir ``~/.jobmanager``):
    ckops_outbox.jsonl          pending events, one JSON object per line
    ckops_parked.jsonl          events the server rejected: {event, reason, parked_at}
    ckops_outbox.corrupt.jsonl  unreadable or invalid lines, kept for a human
    ckops_materials_lost.jsonl  jobs sent with fewer material lines than read:
                                {jmck_ref, reason, at} (next to the parked file)
    ckops_refused.jsonl         events (materials null) that did not fit in a
                                full outbox; queued again when space is free
    ckops_sent.jsonl            recent events the server stored: {event, sent_at}
                                (capped), so they can be sent again after an
                                incident (a forged "applied" answer)

Append = lock + append + flush + fsync. Remove/park = compaction via
temp file + fsync + ``os.replace``. Construction creates no file.
Thread-safe inside one process (one writer process is assumed).

Frozen interface (Phase E, U2):
    Outbox(path=None, parked_path=None, corrupt_path=None)
    Outbox.append(event) -> bool          # False = same event_id already pending
                                          # raises OutboxFull, ValueError
    Outbox.pending(limit=None) -> list[dict]   # FIFO, copies
    Outbox.remove(event_ids) -> int       # number removed
    Outbox.park(event_ids, reason) -> int # number moved to the parked file
    Outbox.count() -> int                 # pending count
    Outbox.parked_count() -> int
    Outbox.note_materials_lost(jmck_ref, reason) -> None
    Outbox.materials_lost_count() -> int
    Outbox.refuse(event) -> bool          # False = refused file full too
    Outbox.requeue_refused() -> int       # number moved back to the outbox
    Outbox.refused_count() -> int
    Outbox.unpark_all() -> int            # parked events back to the outbox
    Outbox.resend_recent() -> int         # sent-journal events back to the outbox
    Outbox.sent_count() -> int
"""

from __future__ import annotations

import copy
import json
import logging
import os
import threading
from datetime import datetime, timezone
from typing import Any, Iterable, Optional

from ckops_events import validate_event
from ckops_stages import CKOPS_DIR, atomic_write_text

logger = logging.getLogger(__name__)

OUTBOX_PATH = os.path.join(CKOPS_DIR, "ckops_outbox.jsonl")
PARKED_PATH = os.path.join(CKOPS_DIR, "ckops_parked.jsonl")
CORRUPT_PATH = os.path.join(CKOPS_DIR, "ckops_outbox.corrupt.jsonl")
MATERIALS_LOST_NAME = "ckops_materials_lost.jsonl"
REFUSED_NAME = "ckops_refused.jsonl"
SENT_NAME = "ckops_sent.jsonl"

WARN_PENDING = 2_000
MAX_PENDING = 20_000
#: Largest outbox file. Every remove/park rewrites the whole file and all
#: pending events stay in memory, so the size must stay bounded.
MAX_OUTBOX_BYTES = 50 * 1024 * 1024
#: Last part of ``MAX_OUTBOX_BYTES`` that only events without materials may
#: use, so large events cannot crowd out later small stage events.
RESERVED_BYTES = 1024 * 1024
#: Largest refused file (events without materials, about 400 bytes each).
MAX_REFUSED_BYTES = 1024 * 1024
#: Caps of the sent journal. Over a cap it is cut to the newest 3/4.
MAX_SENT_ROWS = 2_000
MAX_SENT_BYTES = 5 * 1024 * 1024


class OutboxFull(RuntimeError):
    """Raised by ``Outbox.append`` at ``MAX_PENDING`` pending events or
    when the event would take the file past ``MAX_OUTBOX_BYTES``."""

    code = "outbox_full"


def _append_lines(path: str, lines: Iterable[str]) -> None:
    """Append lines to ``path`` with flush + fsync.

    If the file ends in a torn (unterminated) line, a newline is written
    first so the new line stays parseable.
    """
    target_dir = os.path.dirname(path)
    if target_dir:
        os.makedirs(target_dir, exist_ok=True)
    needs_newline = False
    if os.path.exists(path) and os.path.getsize(path) > 0:
        with open(path, "rb") as fh:
            fh.seek(-1, os.SEEK_END)
            needs_newline = fh.read(1) != b"\n"
    with open(path, "a", encoding="utf-8", newline="\n") as fh:
        if needs_newline:
            fh.write("\n")
        for line in lines:
            fh.write(line + "\n")
        fh.flush()
        os.fsync(fh.fileno())


def _dumps(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":"))


def _line_bytes(event: Any) -> int:
    """Size of one stored outbox line, newline included."""
    return len(_dumps(event).encode("utf-8")) + 1


class Outbox:
    """File-backed FIFO queue of ingest events."""

    def __init__(
        self,
        path: Optional[str] = None,
        parked_path: Optional[str] = None,
        corrupt_path: Optional[str] = None,
    ) -> None:
        self._path = path or OUTBOX_PATH
        self._parked_path = parked_path or PARKED_PATH
        self._corrupt_path = corrupt_path or CORRUPT_PATH
        self.materials_lost_path = os.path.join(
            os.path.dirname(self._parked_path), MATERIALS_LOST_NAME
        )
        self.refused_path = os.path.join(
            os.path.dirname(self._parked_path), REFUSED_NAME
        )
        self.sent_path = os.path.join(
            os.path.dirname(self._parked_path), SENT_NAME
        )
        self._lock = threading.Lock()
        self._events: Optional[tuple[dict[str, Any], ...]] = None
        self._bytes = 0
        self._parked: Optional[int] = None
        self._materials_lost: Optional[int] = None
        self._refused: Optional[int] = None
        self._sent: Optional[int] = None

    # -- loading ---------------------------------------------------------

    def _ensure_loaded(self) -> tuple[dict[str, Any], ...]:
        if self._events is None:
            self._events = self._load()
            self._bytes = sum(_line_bytes(e) for e in self._events)
        return self._events

    def _load(self) -> tuple[dict[str, Any], ...]:
        if not os.path.exists(self._path):
            return ()
        good: list[dict[str, Any]] = []
        bad: list[str] = []
        seen: set[str] = set()
        with open(self._path, "r", encoding="utf-8", errors="replace") as fh:
            for raw in fh:
                line = raw.strip()
                if not line:
                    continue
                try:
                    event = json.loads(line)
                except ValueError:
                    bad.append(line)
                    continue
                if validate_event(event):
                    bad.append(line)
                    continue
                if event["event_id"] in seen:
                    continue
                seen.add(event["event_id"])
                good.append(event)
        if bad:
            logger.warning(
                "CK OPS outbox: %d bad line(s) moved to %s",
                len(bad), self._corrupt_path,
            )
            _append_lines(self._corrupt_path, bad)
            self._rewrite(good)
        events = tuple(good)
        if len(events) >= WARN_PENDING:
            logger.warning("CK OPS outbox has %d pending events", len(events))
        return events

    def _rewrite(self, events: Iterable[dict[str, Any]]) -> None:
        text = "".join(_dumps(e) + "\n" for e in events)
        atomic_write_text(self._path, text)

    # -- public API ------------------------------------------------------

    def append(self, event: dict[str, Any]) -> bool:
        """Append one valid event. Returns False if its id is already pending."""
        errors = validate_event(event)
        if errors:
            raise ValueError("invalid CK OPS event: " + "; ".join(errors))
        with self._lock:
            events = self._ensure_loaded()
            if any(e["event_id"] == event["event_id"] for e in events):
                return False
            if len(events) >= MAX_PENDING:
                raise OutboxFull(
                    f"CK OPS outbox full ({MAX_PENDING} pending events)"
                )
            size = _line_bytes(event)
            limit = MAX_OUTBOX_BYTES
            if event.get("materials") is not None:
                limit -= RESERVED_BYTES
            if self._bytes + size > limit:
                raise OutboxFull(
                    f"CK OPS outbox full ({MAX_OUTBOX_BYTES} bytes)"
                )
            stored = copy.deepcopy(event)
            _append_lines(self._path, [_dumps(stored)])
            self._events = events + (stored,)
            self._bytes += size
            if len(self._events) == WARN_PENDING:
                logger.warning(
                    "CK OPS outbox reached %d pending events", WARN_PENDING
                )
            return True

    def pending(self, limit: Optional[int] = None) -> list[dict[str, Any]]:
        """Return pending events oldest first (deep copies)."""
        with self._lock:
            events = self._ensure_loaded()
            chosen = events if limit is None else events[:max(limit, 0)]
            return [copy.deepcopy(e) for e in chosen]

    def count(self) -> int:
        with self._lock:
            return len(self._ensure_loaded())

    def remove(self, event_ids: Iterable[str]) -> int:
        """Remove events the server stored, by id, and add them to the sent
        journal. Unknown ids are ignored."""
        ids = set(event_ids)
        with self._lock:
            events = self._ensure_loaded()
            kept = tuple(e for e in events if e["event_id"] not in ids)
            removed = len(events) - len(kept)
            if removed:
                self._rewrite(kept)
                self._events = kept
                self._bytes = sum(_line_bytes(e) for e in kept)
                try:
                    self._journal_sent([e for e in events if e["event_id"] in ids])
                except OSError as exc:  # the journal is a recovery aid only
                    logger.warning("CK OPS sent journal write failed (%s)", exc)
            return removed

    def _journal_sent(self, events: list[dict[str, Any]]) -> None:
        """Append to the sent journal; cut it to the newest 3/4 of its caps
        when it is over a cap. Call with the lock held."""
        at = datetime.now(timezone.utc).isoformat(timespec="seconds")
        _append_lines(self.sent_path, [
            _dumps({"event": e, "sent_at": at}) for e in events
        ])
        if self._sent is None:
            self._sent = self._count_lines(self.sent_path)
        else:
            self._sent += len(events)
        if (
            self._sent <= MAX_SENT_ROWS
            and os.path.getsize(self.sent_path) <= MAX_SENT_BYTES
        ):
            return
        with open(self.sent_path, "r", encoding="utf-8", errors="replace") as fh:
            lines = [line.strip() for line in fh if line.strip()]
        keep: list[str] = []
        size = 0
        for line in reversed(lines[-(MAX_SENT_ROWS * 3 // 4):]):
            size += len(line.encode("utf-8")) + 1
            if size > MAX_SENT_BYTES * 3 // 4:
                break
            keep.append(line)
        keep.reverse()
        atomic_write_text(self.sent_path, "".join(k + "\n" for k in keep))
        self._sent = len(keep)

    def park(self, event_ids: Iterable[str], reason: str) -> int:
        """Move pending events to the parked file with a reason.

        The parked file is written (and fsynced) before the outbox is
        compacted, so a crash between the two never loses an event.
        """
        ids = set(event_ids)
        with self._lock:
            events = self._ensure_loaded()
            moving = [e for e in events if e["event_id"] in ids]
            if not moving:
                return 0
            parked_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
            _append_lines(self._parked_path, [
                _dumps({"event": e, "reason": str(reason), "parked_at": parked_at})
                for e in moving
            ])
            kept = tuple(e for e in events if e["event_id"] not in ids)
            self._rewrite(kept)
            self._events = kept
            self._bytes = sum(_line_bytes(e) for e in kept)
            if self._parked is not None:
                self._parked += len(moving)
            logger.warning("CK OPS: parked %d event(s)", len(moving))
            return len(moving)

    def parked_count(self) -> int:
        with self._lock:
            if self._parked is None:
                self._parked = self._count_lines(self._parked_path)
            return self._parked

    def note_materials_lost(self, jmck_ref: str, reason: str) -> None:
        """Record that a job went to CK OPS with fewer material lines than
        were read, so the loss shows in the status widget."""
        at = datetime.now(timezone.utc).isoformat(timespec="seconds")
        with self._lock:
            _append_lines(self.materials_lost_path, [
                _dumps({"jmck_ref": jmck_ref, "reason": str(reason), "at": at})
            ])
            if self._materials_lost is not None:
                self._materials_lost += 1

    def materials_lost_count(self) -> int:
        with self._lock:
            if self._materials_lost is None:
                self._materials_lost = self._count_lines(self.materials_lost_path)
            return self._materials_lost

    def refuse(self, event: dict[str, Any]) -> bool:
        """Keep ``event`` (without materials) in the refused file because the
        outbox is full. Returns False when the refused file is full too."""
        small = {**event, "materials": None}
        errors = validate_event(small)
        if errors:
            raise ValueError("invalid CK OPS event: " + "; ".join(errors))
        line = _dumps(small)
        with self._lock:
            used = (
                os.path.getsize(self.refused_path)
                if os.path.exists(self.refused_path) else 0
            )
            if used + len(line.encode("utf-8")) + 1 > MAX_REFUSED_BYTES:
                return False
            _append_lines(self.refused_path, [line])
            if self._refused is not None:
                self._refused += 1
            return True

    def requeue_refused(self) -> int:
        """Move refused events back to the outbox, oldest first, while they
        fit. Call from one thread only (the sync worker)."""
        moved, left = self._requeue_file(self.refused_path, lambda row: row)
        with self._lock:
            self._refused = left
        return moved

    def unpark_all(self) -> int:
        """Move parked events back to the outbox, oldest first, while they
        fit. The server is idempotent: a stored event comes back as
        ``duplicate``. Call from the sync worker thread only."""
        moved, left = self._requeue_file(self._parked_path, lambda row: row["event"])
        with self._lock:
            self._parked = left
        return moved

    def resend_recent(self) -> int:
        """Move sent-journal events back to the outbox, oldest first, while
        they fit. Call from the sync worker thread only."""
        moved, left = self._requeue_file(self.sent_path, lambda row: row["event"])
        with self._lock:
            self._sent = left
        return moved

    def _requeue_file(self, path: str, event_of: Any) -> tuple[int, int]:
        """Append the events stored in ``path`` to the outbox until it is
        full. Moved rows leave ``path``; unreadable rows stay. Returns
        (moved, rows left)."""
        if not os.path.exists(path):
            return 0, 0
        with self._lock:
            with open(path, "r", encoding="utf-8", errors="replace") as fh:
                lines = [line.strip() for line in fh if line.strip()]
        kept: list[str] = []
        moved = 0
        full = False
        for line in lines:
            if not full:
                try:
                    self.append(event_of(json.loads(line)))
                    moved += 1
                    continue
                except OutboxFull:
                    full = True
                except (ValueError, TypeError, KeyError):
                    logger.warning("CK OPS: unreadable row kept in %s", path)
            kept.append(line)
        if moved:
            with self._lock:
                if kept:
                    atomic_write_text(path, "".join(k + "\n" for k in kept))
                else:
                    os.remove(path)
        return moved, len(kept)

    def refused_count(self) -> int:
        with self._lock:
            if self._refused is None:
                self._refused = self._count_lines(self.refused_path)
            return self._refused

    def sent_count(self) -> int:
        with self._lock:
            if self._sent is None:
                self._sent = self._count_lines(self.sent_path)
            return self._sent

    @staticmethod
    def _count_lines(path: str) -> int:
        if not os.path.exists(path):
            return 0
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            return sum(1 for line in fh if line.strip())
