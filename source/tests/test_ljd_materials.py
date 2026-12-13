"""Tests for source/ljd_materials.py (CabMaster .ljd / _pics.xml materials).

Fixtures in ``fixtures/ljd`` are hand-written, modelled on real jobs read
2026-12-13 (S:\\Jobs\\printed\\SVETKIT 107 GLASS D, ...\\BOND POLICE ZA VANITIES).
Real .ljd files are 0.4-0.8 MB of base64 EMF images; the fixtures keep one
short CDATA image block per label so the parser meets it. Values are made up.
"""

from __future__ import annotations

import os
import shutil

import pytest

import ljd_materials
from ljd_materials import (
    LjdParseError,
    find_label_files,
    material_from_sheet_name,
    parse_ljd_file,
    parse_pics_file,
    sheet_key,
    summarise_ljd_job,
    summarise_pics_job,
)

FIXTURES = os.path.join(os.path.dirname(__file__), "fixtures", "ljd")
WARM_OAK = "16mm Warm Oak"
WARM_OAK_TAPE = "1mm Edging Warm Oak"


def _fixture_dir(tmp_path, job):
    target = tmp_path / job
    shutil.copytree(os.path.join(FIXTURES, job), target)
    return target


def _ljd_paths(folder):
    return sorted(str(p) for p in folder.iterdir() if p.suffix.lower() == ".ljd")


def _field(name, value):
    if value == "":
        return f"<DataField><Name>{name}</Name><Type>Text</Type><Value/></DataField>"
    return f"<DataField><Name>{name}</Name><Type>Text</Type><Value><Text>{value}</Text></Value></DataField>"


def _label(**fields):
    # kwargs cannot hold spaces: "Label_Edge_Top" -> "Label Edge Top".
    body = "".join(
        _field(name.replace("_", " ") if name.startswith(("Label", "Edging")) else name, value)
        for name, value in fields.items()
    )
    return f"<LabelData><DataField><LabelNumber N=\"1\"/></DataField>{body}</LabelData>"


def _ljd(*labels, plate=("2416.0000", "1219.0000")):
    return (
        '<?xml version="1.0"?>\n<LabelJobData>'
        "<LabelDesign><Properties><Name>x</Name></Properties></LabelDesign>"
        f'<Plate><Width W="{plate[0]}"/><Height H="{plate[1]}"/></Plate>'
        + "".join(labels)
        + "</LabelJobData>"
    )


def _write(tmp_path, name, text):
    path = tmp_path / name
    path.write_text(text, encoding="utf-8")
    return str(path)


def _part(sheet, material=WARM_OAK, thickness="16", width="700", length="400", quantity="1", **extra):
    return _label(SheetName=sheet, Material=material, Thickness=thickness, Width=width,
                  Length=length, Quantity=quantity, **extra)


# -- sheet names ------------------------------------------------------------


@pytest.mark.parametrize("name, material", [
    ("Navurban 18mm Tablelands_001", "Navurban 18mm Tablelands"),
    ("16mm Warm Oak_001_Flip", WARM_OAK),
    ("16mm Warm Oak_002_NotNested", WARM_OAK),
    ("16mm Warm Oak_003_flip", WARM_OAK),
    ("16mm Warm Oak", WARM_OAK),
    ("  16mm Warm Oak_004  ", WARM_OAK),
])
def test_material_from_sheet_name(name, material):
    assert material_from_sheet_name(name) == material


def test_sheet_key_ignores_flip_and_not_nested_and_case():
    assert sheet_key("16mm Warm Oak_001_Flip") == sheet_key("16MM WARM OAK_001")
    assert sheet_key("16mm Warm Oak_001_NotNested") == sheet_key("16mm Warm Oak_001")
    assert sheet_key("16mm Warm Oak_001") != sheet_key("16mm Warm Oak_002")


# -- parse_ljd_file ---------------------------------------------------------


def test_parse_real_shaped_svetkit_ljd():
    sheet = parse_ljd_file(os.path.join(FIXTURES, "svetkit", "SVETKIT_GLASS_0001.ljd"))
    assert sheet.plate_length == 2416.0
    assert sheet.plate_width == 1219.0
    assert len(sheet.parts) == 1
    part = sheet.parts[0]
    assert part.sheet_name == "Navurban 18mm Tablelands_001"
    assert part.material == "Navurban 18mm Tablelands"
    assert part.thickness == 18.0
    assert (part.width, part.length, part.quantity) == (640.0, 596.0, 1)
    assert part.edging_code == "2L2S"
    assert part.edges == (
        ("Top", "Navurban 1mm Tablelands Edging"),
        ("Bottom", "Navurban 1mm Tablelands Edging"),
        ("Left", "Navurban 1mm Tablelands Edging"),
        ("Right", "Navurban 1mm Tablelands Edging"),
    )


def test_parse_reads_value_text_child_and_direct_text(tmp_path):
    text = _ljd(
        "<LabelData>"
        "<DataField><Name>SheetName</Name><Value>X_001</Value></DataField>"
        "<DataField><Name>Material</Name><Value><Text>  Mat A  </Text></Value></DataField>"
        "<DataField><Name>Thickness</Name><Value/></DataField>"
        "</LabelData>"
    )
    part = parse_ljd_file(_write(tmp_path, "a.ljd", text)).parts[0]
    assert part.sheet_name == "X_001"
    assert part.material == "Mat A"
    assert part.thickness is None
    assert part.quantity == 1


def test_parse_general_edge_material_used_only_for_flagged_side(tmp_path):
    text = _ljd(_part(
        "M_001",
        **{"Label_Edge_Top": "E", "Label_Edge_Bot": "", "Label_Edge_Material": "Tape G",
           "Label_Edge_Material_Top": "", "Label_Edge_Material_Bottom": ""},
    ))
    part = parse_ljd_file(_write(tmp_path, "a.ljd", text)).parts[0]
    assert part.edges == (("Top", "Tape G"),)


def test_parse_ignores_general_edge_material_without_flags(tmp_path):
    text = _ljd(_part("M_001", **{"Label_Edge_Material": "Tape G"}))
    assert parse_ljd_file(_write(tmp_path, "a.ljd", text)).parts[0].edges == ()


def test_parse_malformed_xml_raises_naming_file(tmp_path):
    path = _write(tmp_path, "bad.ljd", "<LabelJobData><LabelData>")
    with pytest.raises(LjdParseError) as info:
        parse_ljd_file(path)
    assert "bad.ljd" in str(info.value)


def test_parse_missing_file_raises(tmp_path):
    with pytest.raises(LjdParseError):
        parse_ljd_file(str(tmp_path / "missing.ljd"))


def test_parse_refuses_oversize_file(tmp_path, monkeypatch):
    path = _write(tmp_path, "big.ljd", _ljd(_part("M_001")))
    monkeypatch.setattr(ljd_materials, "MAX_LABEL_FILE_BYTES", 10)
    with pytest.raises(LjdParseError) as info:
        parse_ljd_file(path)
    assert "too large" in str(info.value)


def test_label_file_cap_is_8_mb(tmp_path, monkeypatch):
    # Real files are 0.4-0.8 MB; the cap is 10x the largest.
    assert ljd_materials.MAX_LABEL_FILE_BYTES == 8 * 1024 * 1024
    path = _write(tmp_path, "big.ljd", _ljd(_part("M_001")))
    with open(path, "ab") as handle:
        handle.write(b" " * (8 * 1024 * 1024))
    with pytest.raises(LjdParseError, match="too large"):
        parse_ljd_file(path)


@pytest.mark.parametrize(
    ("name", "root", "parse"),
    [("deep.ljd", "LabelJobData", parse_ljd_file),
     ("deep_pics.xml", "Thumbnails", parse_pics_file)],
)
def test_parse_refuses_deep_nesting_with_low_memory(tmp_path, name, root, parse):
    import time
    import tracemalloc

    depth = (1024 * 1024) // len("<a>")
    path = _write(tmp_path, name, f"<{root}>" + "<a>" * depth)
    tracemalloc.start()
    started = time.monotonic()
    try:
        with pytest.raises(LjdParseError, match="nested too deep"):
            parse(path)
        _current, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert peak < 20 * 1024 * 1024
    assert time.monotonic() - started < 5


def test_parse_refuses_too_many_elements_in_one_child(tmp_path):
    count = ljd_materials.MAX_ELEMENTS_PER_CHILD + 1
    text = "<LabelJobData><LabelData>" + "<a/>" * count + "</LabelData></LabelJobData>"
    path = _write(tmp_path, "wide.ljd", text)
    with pytest.raises(LjdParseError, match="too many elements"):
        parse_ljd_file(path)


def test_many_small_root_children_still_parse(tmp_path):
    # The element cap is per root child: a big job with many labels is fine.
    labels = [_part(f"M_{n:03d}") for n in range(1, 400)]
    parsed = parse_ljd_file(_write(tmp_path, "many.ljd", _ljd(*labels)))
    assert len(parsed.parts) == 399


def test_parse_rejects_wrong_root(tmp_path):
    path = _write(tmp_path, "x.ljd", "<?xml version=\"1.0\"?><Other/>")
    with pytest.raises(LjdParseError):
        parse_ljd_file(path)


# -- summarise_ljd_job ------------------------------------------------------


def test_summary_bond_job_counts_distinct_sheets_and_edge_tape(tmp_path):
    folder = _fixture_dir(tmp_path, "bond")
    materials, warnings = summarise_ljd_job(_ljd_paths(folder))
    assert warnings == []
    assert materials == [
        {
            "code": "16mmDswCarcs",
            "description": "16mm DSW Carcase",
            "raw_name": "16mm DSW Carcase",
            "sheets": 1,
            "thickness_mm": 16.0,
            "width_mm": 1219.0,
            "length_mm": 2416.0,
        },
        {
            "code": "16mmWarmOak",
            "description": WARM_OAK,
            "raw_name": WARM_OAK,
            "sheets": 2,
            "thickness_mm": 16.0,
            "width_mm": 1219.0,
            "length_mm": 2416.0,
            # 4 + 2 + 4 x 2 edges; 2(726+140) + (876+593) + 2 x 2(700+416) mm.
            "edge_tapes": [{"raw_name": WARM_OAK_TAPE, "edges": 14, "length_mm": 7665.0}],
        },
    ]


def test_summary_svetkit_job():
    materials, warnings = summarise_ljd_job([os.path.join(FIXTURES, "svetkit", "SVETKIT_GLASS_0001.ljd")])
    assert warnings == []
    assert materials[0]["raw_name"] == "Navurban 18mm Tablelands"
    assert materials[0]["sheets"] == 1
    assert materials[0]["edge_tapes"] == [
        {"raw_name": "Navurban 1mm Tablelands Edging", "edges": 4, "length_mm": 2472.0},
    ]


def test_summary_flip_and_not_nested_sheet_names_do_not_add_sheets(tmp_path):
    paths = [
        _write(tmp_path, "j_0001.ljd", _ljd(_part("16mm Warm Oak_001"), _part("16mm Warm Oak_001_Flip"))),
        _write(tmp_path, "j_0002.ljd", _ljd(_part("16mm Warm Oak_002_NotNested"))),
    ]
    materials, _ = summarise_ljd_job(paths)
    assert [(m["raw_name"], m["sheets"]) for m in materials] == [(WARM_OAK, 2)]


def test_summary_strips_flip_suffix_from_material(tmp_path):
    path = _write(tmp_path, "j.ljd", _ljd(_part("16mm Warm Oak_001_Flip", material="16mm Warm Oak_Flip")))
    materials, _ = summarise_ljd_job([path])
    assert materials[0]["raw_name"] == WARM_OAK


def test_summary_material_from_sheet_name_when_material_empty(tmp_path):
    path = _write(tmp_path, "j.ljd", _ljd(_part("16mm Black_001", material="", thickness="")))
    materials, _ = summarise_ljd_job([path])
    assert materials[0]["raw_name"] == "16mm Black"
    assert materials[0]["thickness_mm"] == 16.0


def test_summary_splits_materials_on_one_sheet_file(tmp_path):
    path = _write(tmp_path, "j.ljd", _ljd(
        _part("16mm Warm Oak_001"), _part("16mm Polar White_001", material="16mm Polar White"),
    ))
    materials, _ = summarise_ljd_job([path])
    assert [(m["raw_name"], m["sheets"]) for m in materials] == [(WARM_OAK, 1), ("16mm Polar White", 1)]


def test_summary_no_edge_tapes_key_when_edge_fields_empty(tmp_path):
    path = _write(tmp_path, "j.ljd", _ljd(_part("16mm Warm Oak_001", **{"Edging_Code": "",
                                                                       "Label_Edge_Material_Top": ""})))
    materials, _ = summarise_ljd_job([path])
    assert "edge_tapes" not in materials[0]


def test_summary_edge_length_from_edging_code_when_sides_unpaired(tmp_path):
    # Top + Bottom only: the side lengths are not known from the sides alone.
    path = _write(tmp_path, "j.ljd", _ljd(_part(
        "M_001", width="700", length="400",
        **{"Edging_Code": "2L", "Label_Edge_Material_Top": "T", "Label_Edge_Material_Bottom": "T"},
    )))
    tape = summarise_ljd_job([path])[0][0]["edge_tapes"][0]
    assert tape == {"raw_name": "T", "edges": 2, "length_mm": 1400.0}


def test_summary_edge_length_none_when_not_derivable(tmp_path):
    path = _write(tmp_path, "j.ljd", _ljd(
        _part("M_001", **{"Label_Edge_Material_Top": "T", "Label_Edge_Material_Left": "T"}),
        _part("M_001", **{"Label_Edge_Material_Top": "T", "Label_Edge_Material_Bottom": "T"}),
        _part("M_001", **{"Label_Edge_Material_Front": "T"}),
    ))
    tape = summarise_ljd_job([path])[0][0]["edge_tapes"][0]
    assert tape == {"raw_name": "T", "edges": 5, "length_mm": None}


def test_summary_two_tapes_on_one_part(tmp_path):
    path = _write(tmp_path, "j.ljd", _ljd(_part(
        "M_001", width="700", length="400",
        **{"Label_Edge_Material_Top": "A", "Label_Edge_Material_Left": "A",
           "Label_Edge_Material_Bottom": "B", "Label_Edge_Material_Right": "B"},
    )))
    tapes = summarise_ljd_job([path])[0][0]["edge_tapes"]
    assert tapes == [
        {"raw_name": "A", "edges": 2, "length_mm": 1100.0},
        {"raw_name": "B", "edges": 2, "length_mm": 1100.0},
    ]


def test_summary_bad_quantity_counts_as_one_with_warning(tmp_path):
    path = _write(tmp_path, "j.ljd", _ljd(_part(
        "M_001", quantity="x", **{"Label_Edge_Material_Front": "T"},
    )))
    materials, warnings = summarise_ljd_job([path])
    assert materials[0]["edge_tapes"][0]["edges"] == 1
    assert any("Quantity" in w for w in warnings)


def test_summary_bad_file_drops_ljd_result_with_warning(tmp_path):
    # Review fix 2026-12-13: a partial .ljd result would send too few sheets.
    good = _write(tmp_path, "good.ljd", _ljd(_part("M_001", material="M")))
    bad = _write(tmp_path, "bad.ljd", "<LabelJobData>")
    materials, warnings = summarise_ljd_job([good, bad])
    assert materials is None
    assert len(warnings) == 1 and "bad.ljd" in warnings[0]


def test_summary_part_without_material_or_sheet_is_skipped(tmp_path):
    path = _write(tmp_path, "j.ljd", _ljd(_part("", material="")))
    materials, warnings = summarise_ljd_job([path])
    assert materials is None
    assert warnings and "no Material" in warnings[0]


def test_summary_all_bad_returns_none(tmp_path):
    assert summarise_ljd_job([_write(tmp_path, "bad.ljd", "nope")])[0] is None
    assert summarise_ljd_job([]) == (None, [])


def test_summary_missing_sheet_name_counts_file_as_one_sheet(tmp_path):
    paths = [
        _write(tmp_path, "a.ljd", _ljd(_label(Material="M", Thickness="16"), _label(Material="M"))),
        _write(tmp_path, "b.ljd", _ljd(_label(Material="M", Thickness="16"))),
    ]
    materials, _ = summarise_ljd_job(paths)
    assert [(m["raw_name"], m["thickness_mm"], m["sheets"]) for m in materials] == [
        ("M", 16.0, 2),
        ("M", None, 1),
    ]


# -- _pics.xml fallback ----------------------------------------------------


def test_parse_pics_file_lists_sheets():
    sheets = parse_pics_file(os.path.join(FIXTURES, "bond", "BONDLauVa_16mm_Matt_Doors_Warm_Oak_pics.xml"))
    assert [s.sheet_name for s in sheets] == [
        "16mm Warm Oak_001", "16mm Warm Oak_001_Flip", "16mm Warm Oak_002", "16mm Warm Oak_002_Flip",
    ]
    assert (sheets[0].plate_length, sheets[0].plate_width) == (2416.0, 1219.0)


def test_summarise_pics_job_ignores_flip_sheets(tmp_path):
    folder = _fixture_dir(tmp_path, "bond")
    pics = sorted(str(p) for p in folder.iterdir() if p.name.endswith("_pics.xml"))
    materials, warnings = summarise_pics_job(pics)
    assert warnings == []
    assert materials == [
        {
            "code": "16mmDswCarcs",
            "description": "16mm DSW Carcase",
            "raw_name": "16mm DSW Carcase",
            "sheets": 1,
            "thickness_mm": 16.0,
            "width_mm": 1219.0,
            "length_mm": 2416.0,
        },
        {
            "code": "16mmWarmOak",
            "description": WARM_OAK,
            "raw_name": WARM_OAK,
            "sheets": 2,
            "thickness_mm": 16.0,
            "width_mm": 1219.0,
            "length_mm": 2416.0,
        },
    ]


def test_summarise_pics_job_bad_file_warns(tmp_path):
    materials, warnings = summarise_pics_job([_write(tmp_path, "j_pics.xml", "<Thumbnails>")])
    assert materials is None
    assert len(warnings) == 1


# -- find_label_files ------------------------------------------------------


def test_find_label_files_in_nc_folders(tmp_path):
    folder = _fixture_dir(tmp_path, "bond")
    nc = [str(folder / "BONDLauVa_16mm_DSW_Carcase_0001.nc")]
    ljd, pics = find_label_files(nc)
    assert [os.path.basename(p) for p in ljd] == [
        "BONDLauVa_16mm_DSW_Carcase_0001.ljd",
        "BONDLauVa_16mm_Matt_Doors_Warm_Oak_0001.ljd",
        "BONDLauVa_16mm_Matt_Doors_Warm_Oak_0002.ljd",
    ]
    assert [os.path.basename(p) for p in pics] == [
        "BONDLauVa_16mm_DSW_Carcase_pics.xml",
        "BONDLauVa_16mm_Matt_Doors_Warm_Oak_pics.xml",
    ]


def test_find_label_files_missing_folder_is_empty(tmp_path):
    assert find_label_files([str(tmp_path / "gone" / "a.nc")]) == ((), ())
    assert find_label_files([]) == ((), ())


def test_summary_error_edge_values_are_skipped_with_warning(tmp_path):
    # Real BOND POLICE ZA VANITIES .ljd files carry "#ERR!" as an edge material.
    path = _write(tmp_path, "j.ljd", _ljd(_part(
        "M_001", **{"Label_Edge_Material_Top": "#ERR!", "Label_Edge_Material_Bottom": "T"},
    )))
    materials, warnings = summarise_ljd_job([path])
    assert [t["raw_name"] for t in materials[0]["edge_tapes"]] == ["T"]
    assert len(warnings) == 1 and "#ERR!" in warnings[0] and "j.ljd" in warnings[0]


def test_summary_edge_length_rounded_to_tenth_mm(tmp_path):
    path = _write(tmp_path, "j.ljd", _ljd(
        _part("M_001", width="748.005", length="608", **{"Label_Edge_Material_Top": "T",
                                                         "Label_Edge_Material_Left": "T"}),
        _part("M_001", width="431.667", length="880", **{"Label_Edge_Material_Top": "T",
                                                         "Label_Edge_Material_Left": "T"}),
    ))
    assert summarise_ljd_job([path])[0][0]["edge_tapes"][0]["length_mm"] == 2667.7
