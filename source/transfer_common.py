"""Shared helpers for the transfer worker threads.

The workers report failures to a workshop operator, not a developer — raw
``[WinError 59]`` text gives no verb to act on. ``describe_failure`` maps the
common Windows error families to plain instructions; the raw exception is
always preserved in the log by the caller's ``logger.exception``.
"""

from __future__ import annotations

import filecmp
import os
import re
from collections import Counter
from pathlib import Path

# Windows error codes that mean "the network path went away".
_NETWORK_WINERRORS = {
    53,  # ERROR_BAD_NETPATH
    59,  # ERROR_UNEXP_NET_ERR
    64,  # ERROR_NETNAME_DELETED
    121,  # ERROR_SEM_TIMEOUT
    1231,  # ERROR_NETWORK_UNREACHABLE
}

_DISK_FULL_WINERRORS = {39, 112}  # ERROR_DISK_FULL, ERROR_DISK_FULL (copy)


def describe_failure(exc: BaseException) -> str:
    """Return an operator-actionable description of *exc*."""
    winerror = getattr(exc, "winerror", None)

    if winerror in _NETWORK_WINERRORS:
        return (
            "Lost the connection to the network drive. Check the S: drive "
            "is available, then try again."
        )
    if isinstance(exc, PermissionError) or winerror == 5:
        return (
            "Access was denied — the file may be open in another program. "
            "Close it and try again."
        )
    if winerror in _DISK_FULL_WINERRORS or getattr(exc, "errno", None) == 28:
        return "The destination drive is full. Free up space and try again."
    if isinstance(exc, FileNotFoundError):
        return "A file has moved or been deleted since the job was scanned."
    return str(exc)


def files_identical(src: str, dst: str) -> bool:
    """Cheap same-file check: size equal and mtime within 2 seconds.

    ``shutil.copy2`` preserves timestamps, so an unchanged file copied
    earlier matches its source. The 2-second tolerance covers FAT-style
    mtime granularity. Any stat failure counts as "not identical" so the
    caller just copies.
    """
    try:
        src_stat = os.stat(src)
        dst_stat = os.stat(dst)
    except OSError:
        return False
    return (
        src_stat.st_size == dst_stat.st_size
        and abs(src_stat.st_mtime - dst_stat.st_mtime) < 2.0
    )


def find_duplicate_basenames(paths: tuple[str, ...]) -> dict[str, list[str]]:
    """Map each colliding basename to the full paths that share it.

    The transfers copy FLAT — every file lands in one folder — so two
    files with the same name in different job subfolders would silently
    overwrite each other. The match ignores case because FAT32, exFAT and
    NTFS do: ``A.nc`` and ``a.NC`` become one file on the target.
    """
    counts = Counter(Path(p).name.casefold() for p in paths)
    by_key: dict[str, list[str]] = {}
    for path in paths:
        key = Path(path).name.casefold()
        if counts[key] > 1:
            by_key.setdefault(key, []).append(path)
    # Key the result by the first path's real name so messages keep its case.
    return {Path(group[0]).name: group for group in by_key.values()}


def find_conflicting_basenames(paths: tuple[str, ...]) -> dict[str, list[str]]:
    """Like ``find_duplicate_basenames`` but ignore byte-identical copies.

    A same-name copy is harmless when every copy has the same content.
    Content is compared byte for byte (not size + mtime) so a different
    file can never pass. An unreadable file counts as a conflict.
    """
    conflicts: dict[str, list[str]] = {}
    for name, group in find_duplicate_basenames(paths).items():
        try:
            same = all(
                filecmp.cmp(group[0], other, shallow=False)
                for other in group[1:]
            )
        except OSError:
            same = False
        if not same:
            conflicts[name] = group
    return conflicts


# "~" + digit is how Windows writes an 8.3 short name (SMITH_~1.NC).
_SHORT_NAME = re.compile(r"~[0-9]")

SHORT_NAME_MESSAGE = (
    "File name looks like a Windows short name; rename it on S: first. "
    "On the target drive it could open a different file:"
)


def find_short_name_aliases(paths: tuple[str, ...]) -> list[str]:
    """Return the paths whose basename looks like an 8.3 short name.

    On FAT32 (and NTFS with 8.3 names on) ``SMITH_~1.NC`` opens the file
    that was written as ``Smith_Kitchen_Long.nc``, so a flat copy of both
    silently overwrites one with the other. The case-insensitive duplicate
    check cannot see this.
    """
    return [p for p in paths if _SHORT_NAME.search(Path(p).name)]


def verify_copies(pairs: list[tuple[str, str]]) -> list[str]:
    """Return the destinations that are not a true copy of their source.

    Run it after ALL copies of a transfer, so a later copy that overwrote an
    earlier destination (a short-name alias) is found. A destination fails
    when its folder does not list its name (it opened a different file) or
    its bytes differ from the source. A read error counts as a failure.
    """
    filecmp.clear_cache()  # copy2 keeps mtimes, so a cached verdict could be stale
    listings: dict[str, set[str]] = {}
    bad: list[str] = []
    for src, dest in pairs:
        folder, name = os.path.split(str(dest))
        try:
            if folder not in listings:
                listings[folder] = {
                    entry.name.casefold() for entry in os.scandir(folder)
                }
            same = name.casefold() in listings[folder] and filecmp.cmp(
                src, dest, shallow=False
            )
        except OSError:
            same = False
        if not same:
            bad.append(str(dest))
    return bad


def describe_duplicates(duplicates: dict[str, list[str]]) -> str:
    """Format a name -> paths map as an indented list for the operator."""
    lines: list[str] = []
    for name, paths in sorted(duplicates.items()):
        lines.append(f"{name}:")
        lines.extend(f"    {p}" for p in paths)
    return "\n".join(lines)
