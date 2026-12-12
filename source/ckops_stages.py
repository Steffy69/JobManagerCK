"""Dedupe record of CK OPS stages already queued, per job ref.

File: ``~/.jobmanager/ckops_stages.json`` = ``{ref: [stage, ...]}``.
Writes are atomic (temp file + fsync + ``os.replace``). Thread-safe.
Nothing is written until the first ``mark``; construction creates no file.

Frozen interface (Phase E, U2):
    StageRecord(path=None)
    StageRecord.has(ref, stage) -> bool
    StageRecord.mark(ref, stage) -> bool   # True if newly recorded
"""

from __future__ import annotations

import json
import logging
import os
import threading
from typing import Optional

logger = logging.getLogger(__name__)

CKOPS_DIR = os.path.join(os.path.expanduser("~"), ".jobmanager")
STAGES_PATH = os.path.join(CKOPS_DIR, "ckops_stages.json")


def atomic_write_text(path: str, text: str) -> None:
    """Write ``text`` to ``path`` via temp file + fsync + ``os.replace``."""
    target_dir = os.path.dirname(path)
    if target_dir:
        os.makedirs(target_dir, exist_ok=True)
    tmp_path = path + ".tmp"
    try:
        with open(tmp_path, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, path)
    finally:
        if os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except OSError:
                pass


class StageRecord:
    """Persistent set of (ref, stage) pairs."""

    def __init__(self, path: Optional[str] = None) -> None:
        self._path = path or STAGES_PATH
        self._lock = threading.Lock()
        self._data: dict[str, tuple[str, ...]] = self._load()

    @property
    def path(self) -> str:
        return self._path

    def _load(self) -> dict[str, tuple[str, ...]]:
        if not os.path.exists(self._path):
            return {}
        try:
            with open(self._path, "r", encoding="utf-8") as fh:
                raw = json.load(fh)
        except (OSError, ValueError) as exc:
            logger.warning(
                "CK OPS stage record unreadable (%s); starting empty",
                type(exc).__name__,
            )
            self._quarantine()
            return {}
        if not isinstance(raw, dict):
            logger.warning("CK OPS stage record is not an object; starting empty")
            self._quarantine()
            return {}
        data: dict[str, tuple[str, ...]] = {}
        for ref, stages in raw.items():
            if isinstance(ref, str) and isinstance(stages, list):
                data[ref] = tuple(s for s in stages if isinstance(s, str))
        return data

    def _quarantine(self) -> None:
        try:
            os.replace(self._path, self._path + ".corrupt")
        except OSError:
            logger.warning("Could not move the bad CK OPS stage record aside")

    def has(self, ref: str, stage: str) -> bool:
        with self._lock:
            return stage in self._data.get(ref, ())

    def mark(self, ref: str, stage: str) -> bool:
        """Record (ref, stage). Returns False if it was already recorded.

        On a write error the in-memory state is rolled back and the
        OSError is raised again.
        """
        with self._lock:
            current = self._data.get(ref, ())
            if stage in current:
                return False
            updated = {**self._data, ref: current + (stage,)}
            payload = {k: list(v) for k, v in updated.items()}
            atomic_write_text(self._path, json.dumps(payload, indent=1))
            self._data = updated
            return True
