""".ljd write race (fix/ljd-write-race, 2026-12-13).

files_ready is sent once per job. If the label files are still being
written or copied when the worker reads them, the job keeps a partial or
fallback materials list for good. These tests pin the guards:

1. The bridge waits until the ``.ljd`` name set is also unchanged on two scans.
2. The worker waits until the label files (names, sizes, mtimes) stop
   changing, bounded, before it parses them.
3. A file whose size changes during the read is a failed file.
4. A truncated ``.ljd`` is a failed file (no partial parts are used).
5. One unreadable ``_pics.xml`` drops the whole ``_pics.xml`` result, so a
   job is never sent with the other material sets only.
"""

from __future__ import annotations

import os
import shutil

import pytest

import ljd_materials
import nc_materials
from ckops_bridge import CkopsBridge
from job_scanner import Job
from job_types import JobFiles, JobType
from ljd_materials import (
    LjdParseError,
    find_stable_label_files,
    parse_ljd_file,
    summarise_ljd_job,
    summarise_pics_job,
)
from nc_materials import summarise_job_materials

FIXTURES = os.path.join(os.path.dirname(__file__), "fixtures", "ljd")
WARM_OAK_LJD = "BONDLauVa_16mm_Matt_Doors_Warm_Oak_0001.ljd"
WARM_OAK_PICS = "BONDLauVa_16mm_Matt_Doors_Warm_Oak_pics.xml"


def _copy_job(tmp_path, job="bond"):
    target = tmp_path / job
    shutil.copytree(os.path.join(FIXTURES, job), target)
    return target


def _nc_paths(folder):
    return sorted(str(p) for p in folder.iterdir() if p.suffix.lower() == ".nc")


class FakeTime:
    """``sleep`` advances ``clock`` and runs one queued file action."""

    def __init__(self, actions=()):
        self.now = 0.0
        self.sleeps = []
        self.actions = list(actions)

    def clock(self):
        return self.now

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.now += seconds
        if self.actions:
            self.actions.pop(0)()


# -- 1. bridge: .ljd name set must be stable too ------------------------------


class _Worker:
    def __init__(self):
        self.requests = []

    def submit(self, request):
        self.requests.append(request)


def _cd_job(ljd):
    base = r"S:\Jobs\Custom Design\J"
    files = JobFiles(
        nc_files=(rf"{base}\a_0001.nc",),
        mdb_files=(),
        wmf_files=(),
        ljd_files=tuple(rf"{base}\{n}" for n in ljd),
        emf_files=(),
    )
    return Job(name="J", path=base, job_type=JobType.CUSTOM_DESIGN, files=files,
               source_folder="Custom Design", display_name="J")


def test_files_ready_waits_while_ljd_set_changes():
    worker = _Worker()
    bridge = CkopsBridge(worker, client=None, now_fn=lambda: "2026-12-13T00:00:00+00:00")
    bridge.on_jobs_scanned([_cd_job(())])
    bridge.on_jobs_scanned([_cd_job(("a_0001.ljd",))])
    assert worker.requests == []
    bridge.on_jobs_scanned([_cd_job(("A_0001.LJD",))])
    assert len(worker.requests) == 1
    assert worker.requests[0].nc_paths == (r"S:\Jobs\Custom Design\J\a_0001.nc",)


# -- 2. worker: wait for stable label files ------------------------------------


def test_stable_files_wait_one_interval(tmp_path):
    folder = _copy_job(tmp_path)
    fake = FakeTime()
    ljd, pics, stable = find_stable_label_files(
        _nc_paths(folder), interval=1.0, max_wait=5.0, sleep=fake.sleep, clock=fake.clock)
    assert stable is True
    assert fake.sleeps == [1.0]
    assert len(ljd) == 3 and len(pics) == 2


def test_no_label_files_do_not_wait(tmp_path):
    nc = tmp_path / "a.nc"
    nc.write_text("%\n", encoding="utf-8")
    fake = FakeTime()
    assert find_stable_label_files([str(nc)], sleep=fake.sleep, clock=fake.clock) == ((), (), True)
    assert fake.sleeps == []


def test_growing_file_waits_until_it_stops(tmp_path):
    folder = _copy_job(tmp_path)
    target = folder / WARM_OAK_LJD

    def grow():
        with open(target, "ab") as handle:
            handle.write(b" ")

    fake = FakeTime([grow, grow])
    _ljd, _pics, stable = find_stable_label_files(
        _nc_paths(folder), interval=1.0, max_wait=10.0, sleep=fake.sleep, clock=fake.clock)
    assert stable is True
    assert fake.sleeps == [1.0, 1.0, 1.0]


def test_new_label_file_resets_the_wait(tmp_path):
    folder = _copy_job(tmp_path)
    moved = tmp_path / WARM_OAK_LJD
    shutil.move(str(folder / WARM_OAK_LJD), str(moved))

    fake = FakeTime([lambda: shutil.move(str(moved), str(folder / WARM_OAK_LJD))])
    ljd, _pics, stable = find_stable_label_files(
        _nc_paths(folder), interval=1.0, max_wait=10.0, sleep=fake.sleep, clock=fake.clock)
    assert stable is True
    assert len(ljd) == 3
    assert fake.sleeps == [1.0, 1.0]


def test_wait_is_bounded(tmp_path):
    folder = _copy_job(tmp_path)
    target = folder / WARM_OAK_LJD

    def grow():
        with open(target, "ab") as handle:
            handle.write(b" ")

    fake = FakeTime([grow] * 100)
    _ljd, _pics, stable = find_stable_label_files(
        _nc_paths(folder), interval=1.0, max_wait=3.0, sleep=fake.sleep, clock=fake.clock)
    assert stable is False
    assert fake.now <= 3.0


def test_unstable_label_files_are_logged_and_still_read(tmp_path, monkeypatch):
    folder = _copy_job(tmp_path)
    monkeypatch.setattr(nc_materials, "find_stable_label_files",
                        lambda nc: (*ljd_materials.find_label_files(nc), False))
    materials, warnings = summarise_job_materials(_nc_paths(folder))
    assert [m["sheets"] for m in materials] == [1, 2]
    assert any("still changing" in w for w in warnings)


# -- 3. size changes during the read -------------------------------------------


def test_size_change_during_read_is_a_failed_file(tmp_path, monkeypatch):
    folder = _copy_job(tmp_path)
    path = str(folder / WARM_OAK_LJD)
    real_fstat = os.fstat

    class _Stat:
        def __init__(self, st):
            self.st_size = st.st_size - 10  # the file grew after fstat

    monkeypatch.setattr(ljd_materials.os, "fstat", lambda fd: _Stat(real_fstat(fd)))
    with pytest.raises(LjdParseError, match="changed while reading"):
        parse_ljd_file(path)


# -- 4. truncated .ljd ------------------------------------------------------------


@pytest.mark.parametrize("keep", [0.25, 0.5, 0.9, 0.99])
def test_truncated_ljd_is_a_failed_file(tmp_path, keep):
    folder = _copy_job(tmp_path)
    target = folder / WARM_OAK_LJD
    data = target.read_bytes()
    target.write_bytes(data[: int(len(data) * keep)])
    with pytest.raises(LjdParseError):
        parse_ljd_file(str(target))
    materials, warnings = summarise_ljd_job(sorted(str(p) for p in folder.glob("*.ljd")))
    assert materials is None
    assert any(WARM_OAK_LJD in w for w in warnings)


# -- 5. one unreadable _pics.xml drops the _pics.xml result ----------------------


def test_one_truncated_pics_drops_pics_result(tmp_path):
    folder = _copy_job(tmp_path)
    target = folder / WARM_OAK_PICS
    target.write_bytes(target.read_bytes()[:200])
    materials, warnings = summarise_pics_job(sorted(str(p) for p in folder.glob("*_pics.xml")))
    assert materials is None
    assert any(WARM_OAK_PICS in w for w in warnings)
