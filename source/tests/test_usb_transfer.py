"""Tests for source/usb_transfer.py.

Pins the duplicate-basename hard stop (a silent overwrite would send the
wrong program to the CNC machine) and per-file failure reporting.
"""

from __future__ import annotations

import os

import pytest

pytest.importorskip("PyQt5.QtWidgets")

from usb_transfer import USBTransferThread, find_duplicate_basenames  # noqa: E402


@pytest.fixture()
def _qapp():
    from PyQt5.QtWidgets import QApplication

    app = QApplication.instance() or QApplication([])
    yield app


def _make_nc(tmp_path, rel_paths):
    paths = []
    for rel in rel_paths:
        p = tmp_path / "src" / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(f"nc:{rel}")
        paths.append(str(p))
    return tuple(paths)


def _run(tmp_path, nc_files):
    target = tmp_path / "usb"
    target.mkdir(exist_ok=True)
    thread = USBTransferThread(nc_files=nc_files, target_drive=str(target))
    finished: list[tuple] = []
    thread.finished.connect(lambda *a: finished.append(a))
    thread.run()
    return target, finished


# ---------------------------------------------------------------------------
# find_duplicate_basenames
# ---------------------------------------------------------------------------


def test_no_duplicates_for_distinct_names() -> None:
    assert find_duplicate_basenames(("/a/one.nc", "/a/two.nc")) == {}


def test_detects_same_name_in_different_folders() -> None:
    dupes = find_duplicate_basenames(
        ("/job/sub1/PART.nc", "/job/sub2/PART.nc", "/job/other.nc")
    )
    assert list(dupes) == ["PART.nc"]
    assert len(dupes["PART.nc"]) == 2


# ---------------------------------------------------------------------------
# USBTransferThread.run
# ---------------------------------------------------------------------------


def test_copies_all_files(_qapp, tmp_path) -> None:
    nc = _make_nc(tmp_path, ["one.nc", "two.nc"])

    target, finished = _run(tmp_path, nc)

    assert finished[0][0] is True
    assert sorted(p.name for p in target.iterdir()) == ["one.nc", "two.nc"]


def test_duplicate_basenames_hard_stop(_qapp, tmp_path) -> None:
    nc = _make_nc(tmp_path, ["sub1/PART.nc", "sub2/PART.nc"])

    target, finished = _run(tmp_path, nc)

    success, message = finished[0]
    assert success is False
    assert "PART.nc" in message
    assert "overwrite" in message
    # Nothing was copied — the stop happens before any file moves.
    assert list(target.iterdir()) == []


def test_missing_source_reported_per_file(_qapp, tmp_path) -> None:
    nc = _make_nc(tmp_path, ["one.nc", "two.nc"])
    os.unlink(nc[0])

    target, finished = _run(tmp_path, nc)

    success, message = finished[0]
    assert success is False
    assert "one.nc" in message
    assert "Copied 1 of 2" in message
    # The other file still made it.
    assert [p.name for p in target.iterdir()] == ["two.nc"]


def test_empty_file_list_fails_cleanly(_qapp, tmp_path) -> None:
    target, finished = _run(tmp_path, ())
    assert finished[0] == (False, "No NC files to copy")


def test_cancel_reports_progress(_qapp, tmp_path) -> None:
    nc = _make_nc(tmp_path, ["one.nc", "two.nc"])
    target = tmp_path / "usb"
    target.mkdir()
    thread = USBTransferThread(nc_files=nc, target_drive=str(target))

    calls = {"count": 0}

    def interruption() -> bool:
        calls["count"] += 1
        return calls["count"] > 1  # allow the first file through

    thread.isInterruptionRequested = interruption  # type: ignore[method-assign]
    finished: list[tuple] = []
    thread.finished.connect(lambda *a: finished.append(a))
    thread.run()

    success, message = finished[0]
    assert success is False
    assert "Cancelled" in message
    assert "copied 1 of 2" in message


# ---------------------------------------------------------------------------
# Case-insensitive collisions (USB/FAT32/exFAT/NTFS ignore case)
# ---------------------------------------------------------------------------


def test_detects_case_variant_names() -> None:
    dupes = find_duplicate_basenames(
        ("/job/a/Smith_WHMR_0001.nc", "/job/b/smith_whmr_0001.NC")
    )
    assert len(dupes) == 1
    (paths,) = dupes.values()
    assert sorted(paths) == [
        "/job/a/Smith_WHMR_0001.nc",
        "/job/b/smith_whmr_0001.NC",
    ]


def test_case_variant_names_hard_stop(_qapp, tmp_path) -> None:
    nc = _make_nc(tmp_path, ["a/Smith_0001.nc", "b/smith_0001.NC"])

    target, finished = _run(tmp_path, nc)

    success, message = finished[0]
    assert success is False
    assert "Smith_0001.nc" in message and "smith_0001.NC" in message
    assert list(target.iterdir()) == []


# ---------------------------------------------------------------------------
# 8.3 short-name aliases and the after-copy check
# ---------------------------------------------------------------------------


def _short_name(path) -> str | None:
    """Windows 8.3 short name of *path*, or None when the volume has none."""
    import ctypes

    buf = ctypes.create_unicode_buffer(512)
    if not ctypes.windll.kernel32.GetShortPathNameW(str(path), buf, 512):
        return None
    short = os.path.basename(buf.value)
    return short if short != os.path.basename(str(path)) else None


def test_short_name_source_refused_before_copy(_qapp, tmp_path) -> None:
    nc = _make_nc(tmp_path, ["a/Smith_Kitchen_Long.nc", "b/SMITH_~1.NC"])

    target, finished = _run(tmp_path, nc)

    success, message = finished[0]
    assert success is False
    assert "SMITH_~1.NC" in message
    assert "short name" in message
    assert list(target.iterdir()) == []


def test_later_copy_overwriting_earlier_one_reports_failure(
    _qapp, tmp_path, monkeypatch
) -> None:
    import shutil

    import usb_transfer

    nc = _make_nc(tmp_path, ["one.nc", "two.nc"])
    real_copy2 = shutil.copy2

    def aliasing_copy2(src, dst):
        # The second copy lands on the first file, as an 8.3 alias does.
        if os.path.basename(str(dst)) == "two.nc":
            dst = os.path.join(os.path.dirname(str(dst)), "one.nc")
        return real_copy2(src, dst)

    monkeypatch.setattr(usb_transfer.shutil, "copy2", aliasing_copy2)

    target, finished = _run(tmp_path, nc)

    success, message = finished[0]
    assert success is False
    assert "one.nc" in message and "two.nc" in message


@pytest.mark.skipif(os.name != "nt", reason="8.3 names are a Windows feature")
def test_real_short_name_alias_is_not_reported_as_success(
    _qapp, tmp_path
) -> None:
    probe = tmp_path / "usb" / "Smith_Kitchen_Long.nc"
    probe.parent.mkdir()
    probe.write_text("probe")
    alias = _short_name(probe)
    probe.unlink()
    if alias is None:
        pytest.skip("this volume makes no 8.3 short names")
    nc = _make_nc(tmp_path, ["a/Smith_Kitchen_Long.nc", f"b/{alias}"])

    target, finished = _run(tmp_path, nc)

    success, message = finished[0]
    assert success is False
    assert "Copied 2 NC files" not in message


def test_verify_copies_finds_a_real_alias_overwrite(tmp_path) -> None:
    """Without the name check, the after-copy check alone catches it."""
    import shutil

    from transfer_common import verify_copies

    src = tmp_path / "src"
    src.mkdir()
    (src / "Smith_Kitchen_Long.nc").write_text("real")
    (src / "planted.nc").write_text("planted")
    target = tmp_path / "usb"
    target.mkdir()
    real_dest = target / "Smith_Kitchen_Long.nc"
    shutil.copy2(src / "Smith_Kitchen_Long.nc", real_dest)
    alias = _short_name(real_dest) if os.name == "nt" else None
    if alias is None:
        pytest.skip("this volume makes no 8.3 short names")
    shutil.copy2(src / "planted.nc", target / alias)

    bad = verify_copies([
        (str(src / "Smith_Kitchen_Long.nc"), str(real_dest)),
        (str(src / "planted.nc"), str(target / alias)),
    ])

    assert sorted(bad) == sorted([str(real_dest), str(target / alias)])
