"""Error reports for the CK OPS Diagnostics screen.

``DiagLogHandler`` turns WARNING+ log records into small report events and
keeps them in ``DiagOutbox`` (``~/.jobmanager/ckops_diag.jsonl``, at most
``MAX_ENTRIES``). The sync worker sends them with ``CkopsClient.send_diagnostics``.

Privacy by construction: an event holds the log FORMAT TEMPLATE
(``record.msg``, never its arguments), the exception TYPE and its frames
(module, function, line), never the exception text. So no job folder name,
customer name, path or API key leaves the PC in a report.
"""

from __future__ import annotations

import json
import logging
import os
import platform
import threading
import time
import traceback
import unicodedata
import uuid
from typing import Callable, Optional

logger = logging.getLogger(__name__)

DEFAULT_PATH = os.path.join(os.path.expanduser("~"), ".jobmanager", "ckops_diag.jsonl")
MAX_ENTRIES = 50
REPEAT_WINDOW_S = 60.0
MESSAGE_MAX = 500
STACK_MAX_BYTES = 8000
MAX_FRAMES = 30
APP = "jobmanagerck"
#: One id per app run (the CK OPS "session").
SESSION_ID = uuid.uuid4().hex[:16]
_HIDDEN = frozenset({"Cc", "Cf", "Zl", "Zp"})
#: Records from these loggers never become reports (no report about reporting).
SKIP_LOGGERS = (__name__,)


def _one_line(value: str, limit: int) -> str:
    text = "".join(" " if unicodedata.category(ch) in _HIDDEN else ch for ch in value[: limit * 2])
    return " ".join(text.split())[:limit]


def _cut_bytes(text: str, limit: int) -> str:
    return text.encode("utf-8")[:limit].decode("utf-8", "ignore")


def stack_of(exc: BaseException) -> str:
    """'Type' then one '  module.function:line' per frame (no source, no text)."""
    frames = traceback.extract_tb(exc.__traceback__)[-MAX_FRAMES:]
    lines = [type(exc).__name__]
    for f in frames:
        module = os.path.splitext(os.path.basename(f.filename))[0]
        lines.append(f"  {module}.{f.name}:{f.lineno or 0}")
    return _cut_bytes("\n".join(lines), STACK_MAX_BYTES)


def _base(version: str, level: str, kind: str) -> dict:
    event = {
        "app": APP, "level": level, "kind": kind, "host": platform.node()[:100] or None,
        "session": SESSION_ID, "request_id": uuid.uuid4().hex,
        "occurred_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }
    if version:
        event["version"] = version
    return {k: v for k, v in event.items() if v is not None}


def event_from_record(record: logging.LogRecord, version: str) -> dict:
    template = record.msg if isinstance(record.msg, str) else type(record.msg).__name__
    event = _base(version, "error" if record.levelno >= logging.ERROR else "warning",
                  "exception" if record.exc_info else "log")
    event["message"] = _one_line(template, MESSAGE_MAX)
    event["context"] = {"logger": record.name[:100], "func": (record.funcName or "")[:100]}
    exc = record.exc_info[1] if record.exc_info else None
    if exc is not None:
        event["error_type"] = type(exc).__name__[:100]
        event["stack"] = stack_of(exc)
    return event


def heartbeat_event(version: str, counts: dict) -> dict:
    event = _base(version, "info", "heartbeat")
    event["context"] = {k: int(v) for k, v in counts.items()}
    return event


class DiagOutbox:
    """A small JSONL queue. Thread-safe; any file error drops the change."""

    def __init__(self, path: Optional[str] = None, clock: Callable[[], float] = time.monotonic) -> None:
        self.path = path or DEFAULT_PATH
        self._clock = clock
        self._lock = threading.Lock()
        self._seen: dict = {}

    def _read(self) -> list:
        try:
            with open(self.path, encoding="utf-8") as handle:
                return [json.loads(line) for line in handle if line.strip()]
        except (OSError, ValueError):
            return []

    def _write(self, events: list) -> None:
        os.makedirs(os.path.dirname(self.path) or ".", exist_ok=True)
        tmp = self.path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as handle:
            handle.writelines(json.dumps(e) + "\n" for e in events)
        os.replace(tmp, self.path)

    def add(self, event: dict) -> bool:
        """Queue ``event``; the same kind of error within ``REPEAT_WINDOW_S`` is queued once."""
        key = (event.get("kind"), event.get("error_type"), event.get("message"))
        now = self._clock()
        with self._lock:
            last = self._seen.get(key)
            if last is not None and now - last < REPEAT_WINDOW_S:
                return False
            self._seen[key] = now
            if len(self._seen) > 1000:
                self._seen.clear()
            try:
                self._write((self._read() + [event])[-MAX_ENTRIES:])
            except OSError:
                return False
        return True

    def take(self, limit: int = 20) -> list:
        """Remove and return up to ``limit`` events (a failed send drops them)."""
        with self._lock:
            events = self._read()
            if not events:
                return []
            try:
                self._write(events[limit:])
            except OSError:
                return []
            return events[:limit]

    def count(self) -> int:
        with self._lock:
            return len(self._read())


class DiagLogHandler(logging.Handler):
    """WARNING+ records into a ``DiagOutbox``. Never raises, never logs itself."""

    def __init__(self, outbox: DiagOutbox, version: str = "") -> None:
        super().__init__(level=logging.WARNING)
        self._outbox = outbox
        self._version = version

    def emit(self, record: logging.LogRecord) -> None:
        if record.name.startswith(SKIP_LOGGERS):
            return
        try:
            self._outbox.add(event_from_record(record, self._version))
        except Exception:  # noqa: BLE001 - a report must never break logging
            pass

    def handleError(self, record: logging.LogRecord) -> None:  # noqa: N802 - logging API
        pass


_default_outbox: Optional[DiagOutbox] = None


def default_outbox() -> Optional[DiagOutbox]:
    """The outbox set up by ``app_logging.setup_logging`` (None before)."""
    return _default_outbox


def set_default_outbox(outbox: Optional[DiagOutbox]) -> None:
    global _default_outbox
    _default_outbox = outbox
