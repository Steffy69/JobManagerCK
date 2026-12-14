"""Status-bar label that shows the CK OPS sync state.

Created only when CK OPS is enabled. It receives the worker signals
(``pendingChanged``, ``parkedChanged``, ``materialsLostChanged``,
``refusedChanged``, ``stateChanged``) through queued
connections and only repaints its own text. It holds no reference to the
worker and does no I/O. Its right-click menu only emits
``resendParkedRequested`` / ``resendRecentRequested``; the bridge connects
them to the worker.
"""

from __future__ import annotations

from PyQt5.QtCore import pyqtSignal, pyqtSlot
from PyQt5.QtWidgets import QLabel, QMenu

STATE_OK = "ok"
STATE_OFFLINE = "offline"
STATE_AUTH_ERROR = "auth_error"
STATE_NOT_ACCEPTED = "not_accepted"

TEXT_OK = "CK OPS ✓"
TEXT_PENDING = "CK OPS: {n} pending"
TEXT_OFFLINE = "CK OPS offline ({n})"
TEXT_FULL = "CK OPS outbox full - {n} not queued"
TEXT_AUTH_ERROR = "CK OPS key rejected"
TEXT_NOT_ACCEPTED = "CK OPS: event not accepted ({n})"
TEXT_PARKED = " ⚠ {n} parked"
TEXT_MATERIALS_LOST = " ⚠ materials not sent"
TEXT_MENU_HINT = "\nRight-click: resend parked or recent events"
ACTION_RESEND_PARKED = "Resend parked events"
ACTION_RESEND_RECENT = "Resend recent events"


def status_text(state: str, pending: int, refused: int = 0) -> str:
    """Return the label text for a worker state, pending and refused count."""
    if state == STATE_AUTH_ERROR:
        return TEXT_AUTH_ERROR
    if refused > 0:
        return TEXT_FULL.format(n=refused)
    if state == STATE_OFFLINE:
        return TEXT_OFFLINE.format(n=pending)
    if state == STATE_NOT_ACCEPTED:
        return TEXT_NOT_ACCEPTED.format(n=pending)
    if pending > 0:
        return TEXT_PENDING.format(n=pending)
    return TEXT_OK


def parked_tooltip(parked: int, materials_lost: int = 0) -> str:
    """Return the tooltip text for the parked and materials-lost counts."""
    noun = "event" if parked == 1 else "events"
    text = f"CK OPS: {parked} parked {noun}"
    if materials_lost > 0:
        text += (
            f"\nCK OPS: materials not sent: {materials_lost} job(s)"
            " (see ckops_materials_lost.jsonl)"
        )
    return text


class CkopsStatusWidget(QLabel):
    """Permanent status-bar label for CK OPS."""

    resendParkedRequested = pyqtSignal()
    resendRecentRequested = pyqtSignal()

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self._state = STATE_OK
        self._pending = 0
        self._parked = 0
        self._materials_lost = 0
        self._refused = 0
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

    @pyqtSlot(int)
    def on_materials_lost_changed(self, lost: int) -> None:
        self._materials_lost = max(0, int(lost))
        self._repaint()

    @pyqtSlot(int)
    def on_refused_changed(self, refused: int) -> None:
        self._refused = max(0, int(refused))
        self._repaint()

    @pyqtSlot(str)
    def on_state_changed(self, state: str) -> None:
        self._state = str(state)
        self._repaint()

    def build_menu(self) -> QMenu:
        """Right-click menu with the two resend actions."""
        menu = QMenu(self)
        menu.addAction(ACTION_RESEND_PARKED, self.resendParkedRequested.emit)
        menu.addAction(ACTION_RESEND_RECENT, self.resendRecentRequested.emit)
        return menu

    def contextMenuEvent(self, event) -> None:  # noqa: N802 - Qt override
        menu = self.build_menu()
        menu.exec_(event.globalPos())
        menu.deleteLater()

    def _repaint(self) -> None:
        text = status_text(self._state, self._pending, self._refused)
        if self._parked > 0:
            text += TEXT_PARKED.format(n=self._parked)
        if self._materials_lost > 0:
            text += TEXT_MATERIALS_LOST
        self.setText(text)
        self.setToolTip(
            parked_tooltip(self._parked, self._materials_lost) + TEXT_MENU_HINT
        )
