"""Worker thread for copying NC files to USB and USB drive detection."""

import ctypes
import logging
import os
import shutil
from pathlib import Path

from PyQt5.QtCore import QThread, pyqtSignal

from transfer_common import (
    SHORT_NAME_MESSAGE,
    describe_duplicates,
    describe_failure,
    find_duplicate_basenames,
    find_short_name_aliases,
    verify_copies,
)

logger = logging.getLogger(__name__)

# Win32 drive type constant for removable media.
_DRIVE_REMOVABLE = 2

# Safety buffer demanded on top of the summed NC file sizes.
_FREE_SPACE_BUFFER_BYTES = 1024 * 1024


def detect_usb_drives() -> list[str]:
    """Return drive letters of removable USB drives (e.g. ['E:', 'F:']).

    Uses Win32 GetDriveTypeW to identify removable media.
    Skips A: and B: (legacy floppy drives).
    """
    drives: list[str] = []
    for code in range(ord("C"), ord("Z") + 1):
        letter = chr(code)
        root = f"{letter}:\\"
        if ctypes.windll.kernel32.GetDriveTypeW(root) == _DRIVE_REMOVABLE:
            drives.append(f"{letter}:")
    logger.debug("Detected USB drives: %s", drives)
    return drives


class USBTransferThread(QThread):
    """Copies .nc files to the root of a USB drive."""

    progress = pyqtSignal(str)
    finished = pyqtSignal(bool, str)

    def __init__(self, nc_files: tuple[str, ...], target_drive: str) -> None:
        super().__init__()
        self._nc_files = nc_files
        self._target = Path(target_drive + "\\")

    def _check_free_space(self) -> str | None:
        """Verify the stick can hold every NC file. Returns error or None.

        The per-file ``getsize`` calls hit the S: share, which is exactly why
        this runs on the worker thread rather than in the click handler.
        """
        required = 0
        for src in self._nc_files:
            try:
                required += os.path.getsize(src)
            except OSError:
                # Missing/unreadable source: the copy loop will report it
                # per-file with a friendlier message; don't block on it here.
                continue

        try:
            free = shutil.disk_usage(self._target).free
        except OSError as exc:
            return f"Could not read the USB drive: {describe_failure(exc)}"

        if free < required + _FREE_SPACE_BUFFER_BYTES:
            required_mb = required // (1024 * 1024) + 1
            free_mb = free // (1024 * 1024)
            return (
                f"Not enough space on {self._target} — need about "
                f"{required_mb} MB but only {free_mb} MB is free. "
                "Delete some files from the USB drive and try again."
            )
        return None

    def run(self) -> None:
        try:
            if not self._target.exists():
                self.finished.emit(False, f"Drive {self._target} not found")
                return

            if not self._nc_files:
                self.finished.emit(False, "No NC files to copy")
                return

            duplicates = find_duplicate_basenames(self._nc_files)
            if duplicates:
                # Always a hard stop, even for identical copies: the
                # operator must see that a job holds the program twice.
                self.finished.emit(
                    False,
                    "Cannot copy — two or more NC files share the same "
                    "name (case is ignored) and would overwrite each other "
                    "on the USB drive.\nRename these on the S: drive "
                    "first:\n\n" + describe_duplicates(duplicates),
                )
                return

            aliases = find_short_name_aliases(self._nc_files)
            if aliases:
                self.finished.emit(
                    False,
                    "Cannot copy — " + SHORT_NAME_MESSAGE + "\n\n"
                    + "\n".join(aliases),
                )
                return

            space_error = self._check_free_space()
            if space_error is not None:
                self.finished.emit(False, space_error)
                return

            total = len(self._nc_files)
            logger.info("Copying %d NC files to %s", total, self._target)

            copied: list[tuple[str, str]] = []
            failures: list[str] = []
            for index, src in enumerate(self._nc_files, start=1):
                if self.isInterruptionRequested():
                    self.finished.emit(
                        False,
                        f"Cancelled — copied {len(copied)} of {total} NC files "
                        f"to {self._target}.",
                    )
                    return
                name = Path(src).name
                self.progress.emit(f"Copying file {index} of {total}: {name}")
                try:
                    dest = self._target / name
                    shutil.copy2(src, dest)
                    copied.append((src, str(dest)))
                except Exception as exc:  # noqa: BLE001 - collected per file
                    logger.exception("Failed to copy %s", src)
                    failures.append(f"{name}: {describe_failure(exc)}")

            # After the whole loop: a later copy can overwrite an earlier one.
            mismatched = verify_copies(copied)
            if mismatched:
                failures.extend(
                    f"{Path(dest).name}: the copy on the USB drive does not "
                    "match the file on S: (check the file names, then copy "
                    "again)"
                    for dest in mismatched
                )

            if failures:
                self.finished.emit(
                    False,
                    f"Copied {len(copied) - len(mismatched)} of {total} NC "
                    f"files to {self._target}. "
                    f"{len(failures)} failed:\n" + "\n".join(failures),
                )
                return

            self.finished.emit(
                True, f"Copied {total} NC files to {self._target}"
            )

        except Exception as exc:  # noqa: BLE001 - worker must never die silently
            logger.exception("USB transfer failed")
            self.finished.emit(
                False, f"USB transfer failed: {describe_failure(exc)}"
            )
