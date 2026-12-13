"""Tests for the Custom Design (CabMaster) file-name fallback (Phase F-H, U4)."""

from __future__ import annotations

import logging

import pytest

from material_resolver import resolve_code
from nc_materials import FILENAME_RE, summarise_job_materials


def _cabmaster(name: str, length: str = "2416.0", width: str = "1219.0", thickness: str = "18.0") -> str:
    return "\r\n".join([
        "%",
        f"O1000 ( {length} x {width} x {thickness} {name.upper()} )",
        "M06 (APPLY VACUUM)",
        "G40 G49 G80 M22",
    ])


CADCODE_BOSTON = "\r\n".join([
    "%",
    "O0789 (PATTERN 1 1210 X 2410 X 16.5 POLYTEC WOODMATT MRMDF 16.5 BOSTON OAK)",
    "(CADCODE 24.8.5: 2026-01-22 17:50:27)",
    "(PANEL SIZE X2410 Y1210 Z16.5)",
])

BOSTON_MATERIAL = "POLYTEC WOODMATT MRMDF 16.5 BOSTON OAK"


def _write(tmp_path, name, text=None):
    path = tmp_path / name
    path.write_bytes((text if text is not None else _cabmaster(name)).encode("utf-8"))
    return str(path)


# -- FILENAME_RE ------------------------------------------------------------


@pytest.mark.parametrize(
    "name, code, sheet",
    [
        ("tim_WMLC_BostnOakWM_01.nc", "BostnOakWM", "01"),
        ("a_b_c_WMLC_BostnOkWM_02.nc", "BostnOkWM", "02"),
        ("TIM_WMLC_WHMR_1.NC", "WHMR", "1"),
        ("job_x_12A_3.nc", "12A", "3"),
    ],
)
def test_filename_re_matches(name, code, sheet):
    match = FILENAME_RE.match(name)
    assert match is not None
    assert (match.group("code"), match.group("sheet")) == (code, sheet)


@pytest.mark.parametrize(
    "name",
    ["nomatch.nc", "GLASS_0001.nc", "a_b_123_01.nc", "a_b_WHMR_01.txt", "a_b_WHMR_x.nc"],
)
def test_filename_re_rejects(name):
    assert FILENAME_RE.match(name) is None


@pytest.mark.parametrize(
    "name,code,sheet",
    [
        ("AnitaRobes_CoastalO_0001.nc", "CoastalO", "0001"),
        ("SVETKIT_GLASS_0001.nc", "GLASS", "0001"),
        ("LED_NEW2026_0003.NC", "NEW2026", "0003"),
    ],
)
def test_filename_re_matches_real_cabmaster_names(name, code, sheet):
    match = FILENAME_RE.match(name)
    assert match is not None
    assert (match.group("code"), match.group("sheet")) == (code, sheet)


# -- resolve_code -----------------------------------------------------------


def test_resolve_code_exact_canonical_any_case():
    result = resolve_code("bostnoakwm")
    assert result == {"status": "resolved", "code": "BostnOakWM", "material": BOSTON_MATERIAL, "warning": None}


def test_resolve_code_single_observed_maps_to_canonical():
    result = resolve_code("BostnOkWM")
    assert result["code"] == "BostnOakWM"
    assert result["material"] == BOSTON_MATERIAL
    assert result["warning"] is None


def test_resolve_code_canonical_wins_over_observed():
    # PWS is a canonical code and also an observed code of another entry.
    result = resolve_code("PWS")
    assert result["status"] == "resolved"
    assert result["code"] == "PWS"


def test_resolve_code_shared_canonical_prefers_entry_without_review():
    # BLACKUW is canonical for 2 entries; the RUSTIC one needs review.
    result = resolve_code("BLACKUW")
    assert result["code"] == "BLACKUW"
    assert result["material"] == "FLEXIPANEL URBANWOOD MRMDF 16.5 BLACK"


def test_resolve_code_shared_canonical_without_review_is_ambiguous():
    result = resolve_code("wmdf")
    assert result["status"] == "ambiguous"
    assert result["code"] == "WMDF"
    assert result["material"] is None
    assert result["warning"]


def test_resolve_code_multiple_observed_sends_upper_case():
    result = resolve_code("mdf")
    assert result["status"] == "ambiguous"
    assert result["code"] == "MDF"
    assert result["material"] is None
    assert "unmapped" in result["warning"]


def test_resolve_code_unknown_sends_upper_case_with_warning():
    result = resolve_code("ZzNew9")
    assert result == {
        "status": "unknown",
        "code": "ZZNEW9",
        "material": None,
        "warning": 'Code "ZzNew9" is not in the canonical map; sent as "ZZNEW9" (unmapped).',
    }


def test_resolve_code_empty():
    assert resolve_code("")["status"] == "unknown"
    assert resolve_code(None)["warning"]


# -- summarise_job_materials fallback --------------------------------------


def test_fallback_canonical_code_from_file_name(tmp_path):
    materials, warnings = summarise_job_materials([_write(tmp_path, "tim_WMLC_BostnOakWM_01.nc")])
    assert materials == [
        {
            "code": "BostnOakWM",
            "description": BOSTON_MATERIAL,
            "raw_name": "BostnOakWM",
            "sheets": 1,
            "thickness_mm": 18.0,
            "width_mm": 1219.0,
            "length_mm": 2416.0,
        }
    ]
    assert len(warnings) == 1 and "taken from the file name" in warnings[0]


def test_fallback_observed_code_with_extra_underscores(tmp_path):
    materials, _ = summarise_job_materials([_write(tmp_path, "a_b_c_WMLC_BostnOkWM_02.nc")])
    assert materials[0]["code"] == "BostnOakWM"
    assert materials[0]["description"] == BOSTON_MATERIAL


def test_fallback_two_sheets_group(tmp_path):
    paths = [_write(tmp_path, "tim_WMLC_BostnOakWM_01.nc"), _write(tmp_path, "tim_WMLC_BostnOkWM_02.nc")]
    materials, _ = summarise_job_materials(paths)
    assert len(materials) == 1
    assert materials[0]["sheets"] == 2


def test_fallback_splits_on_different_sheet_size(tmp_path):
    paths = [
        _write(tmp_path, "tim_WMLC_WHMR_1.nc"),
        _write(tmp_path, "tim_WMLC_WHMR_2.nc", _cabmaster("tim_WMLC_WHMR_2.nc", thickness="16.0")),
    ]
    materials, _ = summarise_job_materials(paths)
    assert [(m["code"], m["thickness_mm"], m["sheets"]) for m in materials] == [
        ("WHMR", 18.0, 1),
        ("WHMR", 16.0, 1),
    ]


def test_mixed_cadcode_and_cabmaster_job(tmp_path):
    paths = [
        _write(tmp_path, "tim_WMLC_BostnOakWM_01.nc", CADCODE_BOSTON),
        _write(tmp_path, "tim_WMLC_BostnOakWM_02.nc"),
        _write(tmp_path, "tim_WMLC_BostnOakWM_03.nc", CADCODE_BOSTON),
    ]
    materials, _ = summarise_job_materials(paths)
    assert [(m["code"], m["sheets"], m["length_mm"]) for m in materials] == [
        ("BostnOakWM", 2, 2410),
        ("BostnOakWM", 1, 2416.0),
    ]
    assert all(m["description"] == BOSTON_MATERIAL for m in materials)


def test_no_code_in_name_is_skipped_with_warning(tmp_path, caplog):
    good = _write(tmp_path, "tim_WMLC_WHMR_1.nc")
    bad = _write(tmp_path, "nomatch.nc")
    with caplog.at_level(logging.WARNING, logger="nc_materials"):
        materials, warnings = summarise_job_materials([good, bad])
    assert len(materials) == 1 and materials[0]["code"] == "WHMR"
    skipped = [w for w in warnings if "nomatch.nc" in w]
    assert len(skipped) == 1 and "file-name fallback" in skipped[0]
    assert "Skipping unparseable .nc file" in caplog.text


def test_code_in_name_but_no_cabmaster_header_is_skipped(tmp_path):
    path = _write(tmp_path, "tim_WMLC_WHMR_1.nc", "%\r\nG21\r\nM06\r\n")
    materials, warnings = summarise_job_materials([path])
    assert materials is None
    assert len(warnings) == 1 and "CabMaster" in warnings[0]


def test_unknown_code_passes_through_upper_case(tmp_path):
    materials, warnings = summarise_job_materials([_write(tmp_path, "job_x_ZzNew9_01.nc")])
    assert materials[0]["code"] == "ZZNEW9"
    assert materials[0]["description"] == "ZZNEW9"
    assert any("not in the canonical map" in w for w in warnings)


def test_all_files_fail_returns_none(tmp_path):
    paths = [_write(tmp_path, "nomatch.nc"), _write(tmp_path, "GLASS_0001.nc"), str(tmp_path / "x_y_WHMR_1.nc")]
    materials, warnings = summarise_job_materials(paths)
    assert materials is None
    assert len(warnings) == 3
