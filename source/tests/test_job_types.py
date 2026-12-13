"""Tests for source/job_types.py job id and display name."""

from __future__ import annotations

from job_types import JobFiles, build_display_name, extract_job_id


def _files(*mdb: str) -> JobFiles:
    return JobFiles(
        nc_files=(),
        mdb_files=tuple(rf"S:\Jobs\X\{m}" for m in mdb),
        wmf_files=(),
        ljd_files=(),
        emf_files=(),
    )


def test_single_digit_stem_is_the_job_id() -> None:
    assert extract_job_id(_files("12345.mdb")) == "12345"


def test_explorer_copy_beside_the_real_file_is_ignored() -> None:
    # " " sorts before ".", so the copy came first and was used before.
    files = _files("12345 - Copy.mdb", "12345.mdb")
    assert extract_job_id(files) == "12345"
    assert build_display_name("Smith", files) == "Smith-12345"


def test_same_stem_twice_is_one_id() -> None:
    assert extract_job_id(_files("a/12345.mdb", "b/12345.MDB")) == "12345"


def test_two_different_digit_stems_give_no_id() -> None:
    files = _files("12345.mdb", "67890.mdb")
    assert extract_job_id(files) is None
    assert build_display_name("Smith", files) == "Smith"


def test_no_digit_stem_gives_no_id() -> None:
    files = _files("12345 - Copy.mdb", "1234567890.mdb")
    assert extract_job_id(files) is None
    assert build_display_name("Smith", files) == "Smith"


def test_no_mdb_gives_no_id() -> None:
    assert extract_job_id(_files()) is None
