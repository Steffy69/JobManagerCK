"""Tests for source/nc_materials.py — every nc-parser.js case plus job summary."""

from __future__ import annotations

import logging

import pytest

from nc_materials import (
    KNOWN_CADCODE_VERSION,
    CabMasterDims,
    NcParseError,
    parse_cabmaster_dims,
    parse_nc_file,
    parse_nc_header_text,
    summarise_job_materials,
)

HEADER_LAMINEX = "\n".join([
    "%",
    "O0853 (PATTERN 1 1210 X 2410 X 16.5 LAMINEX NATURAL MRMDF 16.5 SUBLIME TEAK)",
    "(CADCODE 24.8.5: 2026-05-25 18:11:54)",
    "(PANEL SIZE X2410 Y1210 Z16.5)",
    "(C:\\CADCode\\Cfg\\Tool Files\\AndersonSpectraPlus48-CK_12to25x2Wing.mdb)",
])

HEADER_SHOPMATERIALS = "\n".join([
    "%",
    "O0851 (PATTERN 1 1210 X 2410 X 16.5 SHOPMATERIALS AVAILABLE HMRPB 16.5 WHITE CARCASE)",
    "(CADCODE 24.8.5: 2026-05-25 18:11:47)",
    "(PANEL SIZE X2410 Y1210 Z16.5)",
    "(C:\\CADCode\\Cfg\\Tool Files\\AndersonSpectraPlus48-CK_12to25x3Wing.mdb)",
])

HEADER_SINGLE_THICKNESS = "\n".join([
    "%",
    "O0750 (PATTERN 1 1210 X 2410 POLYTEC WOODMATT MRMDF 16.5 BOSTON OAK)",
    "(CADCODE 24.8.5: 2025-11-29 16:31:12)",
    "(PANEL SIZE X2410 Y1210 Z16.5)",
])

# Real CO header read 2026-12-12 from
# S:\Jobs\Cabinetry Online\Dragan #654254 Paddington\Drag_paddington_WHMR_01.nc
HEADER_REAL_CO = "\r\n".join([
    "%",
    "O0956 (PATTERN 1 1210 X 2410 X 16.5 SHOPMATERIALS AVAILABLE HMRPB 16.5 WHITE CARCASE)",
    "(CADCODE 24.8.5: 2026-12-02 17:33:37)",
    "(PANEL SIZE X2410 Y1210 Z16.5)",
    "(C:\\CADCode\\Cfg\\Tool Files\\AndersonSpectraPlus48-CK_12to25x3Wing.mdb)",
    "G21",
    "()",
    "M06 (APPLY VACUUM)",
])

# Real Custom Design (CabMaster) header read 2026-12-12 from
# S:\Jobs\Printed\SVETKIT 107 GLASS D\SVETKIT_GLASS_0001.nc (job has .ljd files).
HEADER_REAL_CABMASTER = "\r\n".join([
    "%",
    "O1000 ( 2416.0 x 1219.0 x 18.0 SVETKIT_GLASS_0001.NC )",
    "M06 (APPLY VACUUM)",
    "G40 G49 G80 M22",
    "G91 G28 Z0 B0 M25 M15",
])


# -- parse_nc_header_text (1:1 with nc-parser.test.js) ---------------------


def test_parses_laminex_example_header():
    r = parse_nc_header_text(HEADER_LAMINEX)
    assert r.program_number == "0853"
    assert r.sheet_number == 1
    assert r.sheet_width == 1210
    assert r.sheet_length == 2410
    assert r.thickness == 16.5
    assert r.nominal_thickness == 16
    assert r.material_raw == "LAMINEX NATURAL MRMDF 16.5 SUBLIME TEAK"
    assert r.cadcode_version == "24.8.5"
    assert r.cadcode_version_expected is True
    assert r.generated_at == "2026-05-25 18:11:54"
    assert r.pix_prefix == "00853"
    assert r.warnings == ()


def test_parses_multi_word_shopmaterials_supplier_header():
    r = parse_nc_header_text(HEADER_SHOPMATERIALS)
    assert r.program_number == "0851"
    assert r.sheet_number == 1
    assert r.material_raw == "SHOPMATERIALS AVAILABLE HMRPB 16.5 WHITE CARCASE"
    assert r.pix_prefix == "00851"
    assert r.warnings == ()


def test_preserves_leading_zeros_on_program_number():
    r = parse_nc_header_text(HEADER_SHOPMATERIALS)
    assert isinstance(r.program_number, str)
    assert r.program_number == "0851"


def test_floors_thickness_for_nominal_thickness():
    r = parse_nc_header_text(HEADER_LAMINEX.replace("16.5", "18.5"))
    assert r.thickness == 18.5
    assert r.nominal_thickness == 18


def test_handles_crlf_line_endings():
    r = parse_nc_header_text(HEADER_SHOPMATERIALS.replace("\n", "\r\n"))
    assert r.program_number == "0851"
    assert r.sheet_number == 1


def test_handles_missing_leading_percent_line():
    r = parse_nc_header_text("\n".join(HEADER_SHOPMATERIALS.split("\n")[1:]))
    assert r.program_number == "0851"


def test_handles_extra_whitespace_around_tokens():
    messy = "\n".join([
        "%",
        "  O0851   (PATTERN  1   1210 X  2410  X 16.5  SHOPMATERIALS AVAILABLE HMRPB 16.5 WHITE CARCASE)  ",
        "  (CADCODE 24.8.5 : 2026-05-25 18:11:47)  ",
    ])
    r = parse_nc_header_text(messy)
    assert r.program_number == "0851"
    assert r.sheet_width == 1210
    assert r.sheet_length == 2410


def test_flags_unexpected_cadcode_version_without_raising():
    r = parse_nc_header_text(HEADER_LAMINEX.replace("24.8.5", "25.0.0"))
    assert r.cadcode_version == "25.0.0"
    assert r.cadcode_version_expected is False
    assert len(r.warnings) == 1
    assert "Unexpected CadCode version" in r.warnings[0]


def test_warns_when_panel_size_disagrees_with_pattern_line():
    header = HEADER_LAMINEX.replace("(PANEL SIZE X2410 Y1210 Z16.5)", "(PANEL SIZE X9999 Y1210 Z16.5)")
    r = parse_nc_header_text(header)
    assert len(r.warnings) == 1
    assert "PANEL SIZE line" in r.warnings[0]
    assert "(width 1210 X length 2410, swapped)" in r.warnings[0]


def test_known_cadcode_version_matches_fixtures():
    assert KNOWN_CADCODE_VERSION == "24.8.5"


def test_falls_back_to_panel_size_z_when_pattern_omits_thickness():
    r = parse_nc_header_text(HEADER_SINGLE_THICKNESS)
    assert r.program_number == "0750"
    assert r.sheet_number == 1
    assert r.sheet_width == 1210
    assert r.sheet_length == 2410
    assert r.thickness == 16.5
    assert r.nominal_thickness == 16
    assert r.material_raw == "POLYTEC WOODMATT MRMDF 16.5 BOSTON OAK"
    assert len(r.warnings) == 1
    assert "PANEL SIZE line instead" in r.warnings[0]


def test_raises_when_thickness_cannot_be_determined():
    text = "\n".join([
        "%",
        "O0750 (PATTERN 1 1210 X 2410 POLYTEC WOODMATT MRMDF 16.5 BOSTON OAK)",
        "(CADCODE 24.8.5: 2025-11-29 16:31:12)",
    ])
    with pytest.raises(NcParseError):
        parse_nc_header_text(text, "no-thickness.nc")


def test_raises_naming_source_when_program_line_malformed():
    bad = "\n".join(["%", "THIS IS NOT A PROGRAM LINE", "(CADCODE 24.8.5: 2026-05-25 18:11:47)"])
    with pytest.raises(NcParseError) as info:
        parse_nc_header_text(bad, "weird-file.nc")
    assert "weird-file.nc" in str(info.value)
    assert "Line 2" in str(info.value)
    assert info.value.source == "weird-file.nc"


def test_raises_when_cadcode_version_line_malformed():
    bad = "\n".join([
        "%",
        "O0851 (PATTERN 1 1210 X 2410 X 16.5 SHOPMATERIALS AVAILABLE HMRPB 16.5 WHITE CARCASE)",
        "NOT A VERSION LINE",
    ])
    with pytest.raises(NcParseError):
        parse_nc_header_text(bad, "weird-file.nc")


def test_raises_on_empty_input():
    with pytest.raises(NcParseError):
        parse_nc_header_text("")


def test_raises_on_header_with_too_few_content_lines():
    with pytest.raises(NcParseError):
        parse_nc_header_text("%\nO0851 (PATTERN 1 1210 X 2410 X 16.5 WHATEVER)")


# -- parse_nc_file (1:1 with nc-parser.test.js) ----------------------------


def test_reads_only_header_of_large_file(tmp_path, monkeypatch):
    path = tmp_path / "big.nc"
    path.write_text(HEADER_SHOPMATERIALS + "\n" + "N100 G01 X100 Y100\n" * 50000, encoding="utf-8")

    sizes = []
    real_open = open

    def spy_open(*args, **kwargs):
        handle = real_open(*args, **kwargs)
        real_read = handle.read

        def read(n=-1):
            sizes.append(n)
            return real_read(n)

        handle.read = read
        return handle

    monkeypatch.setattr("builtins.open", spy_open)
    r = parse_nc_file(str(path))
    assert r.program_number == "0851"
    assert r.pix_prefix == "00851"
    assert sizes == [4096]


def test_raises_naming_path_for_missing_file(tmp_path):
    missing = tmp_path / "does-not-exist-nc-parser-test.nc"
    with pytest.raises(NcParseError) as info:
        parse_nc_file(str(missing))
    assert "does-not-exist-nc-parser-test.nc" in str(info.value)


# -- Python-only: real headers (decision D4) and empty file ----------------


def test_real_co_header_parses(tmp_path):
    path = tmp_path / "Drag_paddington_WHMR_01.nc"
    path.write_bytes(HEADER_REAL_CO.encode("utf-8"))
    r = parse_nc_file(str(path))
    assert r.program_number == "0956"
    assert r.material_raw == "SHOPMATERIALS AVAILABLE HMRPB 16.5 WHITE CARCASE"
    assert r.warnings == ()


def test_real_cabmaster_header_raises(tmp_path):
    path = tmp_path / "SVETKIT_GLASS_0001.nc"
    path.write_bytes(HEADER_REAL_CABMASTER.encode("utf-8"))
    with pytest.raises(NcParseError):
        parse_nc_file(str(path))


def test_real_cabmaster_header_dims_are_length_width_thickness(tmp_path):
    # Real CabMaster headers (SVETKIT 107 GLASS D, AnitaRobes Coastal Oak,
    # LED_NEW2026) all read "<long side> x <short side> x <thickness>".
    path = tmp_path / "SVETKIT_GLASS_0001.nc"
    path.write_bytes(HEADER_REAL_CABMASTER.encode("utf-8"))
    assert parse_cabmaster_dims(str(path)) == CabMasterDims("1000", 2416.0, 1219.0, 18.0)


def test_cabmaster_dims_none_for_cadcode_missing_or_empty_file(tmp_path):
    cadcode = tmp_path / "co.nc"
    cadcode.write_bytes(HEADER_REAL_CO.encode("utf-8"))
    empty = tmp_path / "empty.nc"
    empty.write_bytes(b"")
    assert parse_cabmaster_dims(str(cadcode)) is None
    assert parse_cabmaster_dims(str(empty)) is None
    assert parse_cabmaster_dims(str(tmp_path / "missing.nc")) is None


def test_empty_file_raises(tmp_path):
    path = tmp_path / "empty.nc"
    path.write_bytes(b"")
    with pytest.raises(NcParseError, match="File is empty"):
        parse_nc_file(str(path))


# -- summarise_job_materials -----------------------------------------------


def _write(tmp_path, name, text):
    path = tmp_path / name
    path.write_text(text, encoding="utf-8")
    return str(path)


def test_summary_groups_sheets_by_material_and_size(tmp_path):
    paths = [
        _write(tmp_path, "a_WHMR_1.nc", HEADER_SHOPMATERIALS),
        _write(tmp_path, "a_WHMR_2.nc", HEADER_SHOPMATERIALS.replace("O0851", "O0852")),
        _write(tmp_path, "a_Teak_1.nc", HEADER_LAMINEX),
    ]
    materials, warnings = summarise_job_materials(paths)
    assert warnings == []
    assert materials == [
        {
            "code": "WHMR",
            "description": "SHOPMATERIALS AVAILABLE HMRPB 16.5 WHITE CARCASE",
            "raw_name": "SHOPMATERIALS AVAILABLE HMRPB 16.5 WHITE CARCASE",
            "sheets": 2,
            "thickness_mm": 16.5,
            "width_mm": 1210,
            "length_mm": 2410,
        },
        {
            "code": "SublmeTk",
            "description": "LAMINEX NATURAL MRMDF 16.5 SUBLIME TEAK",
            "raw_name": "LAMINEX NATURAL MRMDF 16.5 SUBLIME TEAK",
            "sheets": 1,
            "thickness_mm": 16.5,
            "width_mm": 1210,
            "length_mm": 2410,
        },
    ]


def test_summary_splits_same_material_with_different_sheet_size(tmp_path):
    big = HEADER_SHOPMATERIALS.replace("1210 X 2410", "1220 X 3600").replace(
        "X2410 Y1210", "X3600 Y1220"
    )
    paths = [_write(tmp_path, "s1.nc", HEADER_SHOPMATERIALS), _write(tmp_path, "s2.nc", big)]
    materials, _ = summarise_job_materials(paths)
    assert [m["sheets"] for m in materials] == [1, 1]
    assert materials[1]["length_mm"] == 3600


def test_summary_dedupes_by_lower_basename(tmp_path):
    first = _write(tmp_path, "Job_WHMR_1.nc", HEADER_SHOPMATERIALS)
    sub = tmp_path / "copy"
    sub.mkdir()
    second = _write(sub, "JOB_whmr_1.NC", HEADER_SHOPMATERIALS)
    materials, _ = summarise_job_materials([first, second, first])
    assert materials[0]["sheets"] == 1


def test_summary_skips_bad_files_with_warning(tmp_path, caplog):
    good = _write(tmp_path, "good.nc", HEADER_SHOPMATERIALS)
    bad = _write(tmp_path, "cabmaster.nc", HEADER_REAL_CABMASTER)
    with caplog.at_level(logging.WARNING, logger="nc_materials"):
        materials, warnings = summarise_job_materials([good, bad])
    assert materials[0]["sheets"] == 1
    assert len(materials) == 1
    assert len(warnings) == 1 and "cabmaster.nc" in warnings[0]
    assert "Skipping unparseable .nc file" in caplog.text


def test_summary_all_bad_returns_none(tmp_path):
    paths = [
        _write(tmp_path, "c1.nc", HEADER_REAL_CABMASTER),
        str(tmp_path / "missing.nc"),
    ]
    materials, warnings = summarise_job_materials(paths)
    assert materials is None
    assert len(warnings) == 2


def test_summary_no_files_returns_none():
    assert summarise_job_materials([]) == (None, [])


def test_summary_carries_header_warnings_with_file_name(tmp_path):
    path = _write(tmp_path, "single.nc", HEADER_SINGLE_THICKNESS)
    materials, warnings = summarise_job_materials([path])
    assert materials[0]["code"] == "BostnOakWM"
    assert warnings and warnings[0].startswith("single.nc: ")
    assert "PANEL SIZE line instead" in warnings[0]


def test_summary_unknown_material_gets_proposed_code(tmp_path):
    header = HEADER_SHOPMATERIALS.replace(
        "SHOPMATERIALS AVAILABLE HMRPB 16.5 WHITE CARCASE", "POLYTEC SOMENEW MRMDF 16.5 GALACTIC MAUVE"
    )
    materials, _ = summarise_job_materials([_write(tmp_path, "new.nc", header)])
    assert materials[0]["code"] == "GalctcMav"
    assert materials[0]["description"] == "POLYTEC SOMENEW MRMDF 16.5 GALACTIC MAUVE"
