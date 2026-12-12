"""Status-bar label that shows the CK OPS sync state.

Created only when CK OPS is enabled. It receives the worker signals
(``pendingChanged``, ``parkedChanged``, ``stateChanged``) through queued
connections and only repaints its own text. It holds no reference to the
worker and does no I/O.
"""

from __future__ import annotations

from PyQt5.QtCore import pyqtSlot
from PyQt5.QtWidgets import QLabel

STATE_OK = "ok"
STATE_OFFLINE = "offline"
STATE_AUTH_ERROR = "auth_error"

TEXT_OK = "CK OPS ✓"
TEXT_PENDING = "CK OPS: {n} pending"
TEXT_OFFLINE = "CK OPS offline ({n})"
TEXT_AUTH_ERROR = "CK OPS key rejected"


def status_text(state: str, pending: int) -> str:
    """Return the label text for a worker state and pending count."""
    if state == STATE_AUTH_ERROR:
        return TEXT_AUTH_ERROR
    if state == STATE_OFFLINE:
        return TEXT_OFFLINE.format(n=pending)
    if pending > 0:
        return TEXT_PENDING.format(n=pending)
    return TEXT_OK


def parked_tooltip(parked: int) -> str:
    """Return the tooltip text for the parked count."""
    noun = "event" if parked == 1 else "events"
    return f"CK OPS: {parked} parked {noun}"


class CkopsStatusWidget(QLabel):
    """Permanent status-bar label for CK OPS."""

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self._state = STATE_OK
        self._pending = 0
        self._parked = 0
        self.setObjectName("ckopsStatusLabel")
        self._repaint()

    @property
    def state(self) -> str:
        return self._state

    @property
    def pending(self) -> int:
        return self._pending

    @property
    def parked(self) -> int:
        return self._parked

    @pyqtSlot(int)
    def on_pending_changed(self, pending: int) -> None:
        self._pending = max(0, int(pending))
        self._repaint()

    @pyqtSlot(int)
    def on_parked_changed(self, parked: int) -> None:
        self._parked = max(0, int(parked))
        self._repaint()

    @pyqtSlot(str)
    def on_state_changed(self, state: str) -> None:
        self._state = str(state)
        self._repaint()

    def _repaint(self) -> None:
        self.setText(status_text(self._state, self._pending))
        self.setToolTip(parked_tooltip(self._parked))
