"""File logging and error capture for JobManagerCK.

The packaged exe is built with ``console=False``, so stderr goes nowhere.
``setup_logging`` gives the app:

- ``~/.jobmanager/logs/jobmanager.jsonl``: one JSON object per line
  (time, level, logger, message, module, function, line, exception type
  and traceback), 2 MB x 5 files. This file stays on the PC.
- ``sys.excepthook`` and ``threading.excepthook``: an uncaught error is
  logged (it used to vanish with the console).
- ``faulthandler`` into ``logs/faults.log``: a hard crash (access
  violation in a Qt or printer driver) still leaves a trace.
- A ``DiagLogHandler``: WARNING+ records become CK OPS error reports
  (format template + error type + frames only; see diag_outbox.py).

Any failure to set up a file is swallowed: logging must never stop the app.
"""

from __future__ import annotations

import faulthandler
import json
import logging
import os
import sys
import threading
import time
from logging.handlers import RotatingFileHandler
from typing import Any, Optional

import diag_outbox

LOG_DIR = os.path.join(os.path.expanduser("~"), ".jobmanager", "logs")
LOG_PATH = os.path.join(LOG_DIR, "jobmanager.jsonl")
FAULT_PATH = os.path.join(LOG_DIR, "faults.log")
LOG_MAX_BYTES = 2_000_000
LOG_BACKUPS = 5

_fault_file: Any = None


class JsonFormatter(logging.Formatter):
    """One JSON object per line. Never raises."""

    def format(self, record: logging.LogRecord) -> str:
        try:
            doc = {
                "ts": time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(record.created))
                + f".{int(record.msecs):03d}",
                "level": record.levelname,
                "logger": record.name,
                "msg": " ".join(record.getMessage().split()),
                "module": record.module,
                "func": record.funcName,
                "line": record.lineno,
            }
            if record.exc_info and record.exc_info[1] is not None:
                doc["exc_type"] = type(record.exc_info[1]).__name__
                doc["traceback"] = self.formatException(record.exc_info)
            return json.dumps(doc, ensure_ascii=False)
        except Exception:  # noqa: BLE001
            return json.dumps({"level": record.levelname, "msg": str(record.msg)[:500]})


def _log_uncaught(exc_type: type, exc: BaseException, tb: Any, where: str) -> None:
    logging.getLogger("uncaught").critical(
        "Uncaught error in %s", where, exc_info=(exc_type, exc, tb)
    )


def install_excepthooks() -> None:
    """Log uncaught errors of the main thread and of other threads."""
    previous = sys.excepthook

    def hook(exc_type, exc, tb):
        if not issubclass(exc_type, KeyboardInterrupt):
            _log_uncaught(exc_type, exc, tb, "the main thread")
        previous(exc_type, exc, tb)

    def thread_hook(args):
        if args.exc_type is not SystemExit:
            name = args.thread.name if args.thread is not None else "?"
            _log_uncaught(args.exc_type, args.exc_value, args.exc_traceback, f"thread {name}")

    sys.excepthook = hook
    threading.excepthook = thread_hook


def setup_logging(
    level: int = logging.INFO,
    version: str = "",
    log_dir: Optional[str] = None,
    outbox: Optional[diag_outbox.DiagOutbox] = None,
) -> None:
    """Configure root logging, the excepthooks, faulthandler and error reports."""
    global _fault_file
    directory = log_dir or LOG_DIR
    root = logging.getLogger()
    root.setLevel(level)

    stream = logging.StreamHandler()
    stream.setFormatter(logging.Formatter("%(levelname)s: %(message)s"))
    root.addHandler(stream)

    try:
        os.makedirs(directory, exist_ok=True)
        file_handler = RotatingFileHandler(
            os.path.join(directory, os.path.basename(LOG_PATH)),
            maxBytes=LOG_MAX_BYTES,
            backupCount=LOG_BACKUPS,
            encoding="utf-8",
        )
        file_handler.setFormatter(JsonFormatter())
        root.addHandler(file_handler)
    except OSError:  # pragma: no cover - depends on host FS state
        root.exception("Could not set up file logging in %s", directory)

    try:
        _fault_file = open(os.path.join(directory, os.path.basename(FAULT_PATH)), "a", encoding="utf-8")
        faulthandler.enable(file=_fault_file, all_threads=True)
    except OSError:  # pragma: no cover - depends on host FS state
        root.warning("Could not set up the crash trace file")

    reports = outbox or diag_outbox.DiagOutbox()
    diag_outbox.set_default_outbox(reports)
    root.addHandler(diag_outbox.DiagLogHandler(reports, version))
    install_excepthooks()
