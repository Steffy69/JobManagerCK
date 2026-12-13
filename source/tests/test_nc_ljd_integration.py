"""summarise_job_materials source order: .ljd, then _pics.xml, then .nc headers."""

from __future__ import annotations

import os
import shutil

from ckops_events import build_event
from nc_materials import is_extra_side_file, summarise_job_materials

FIXTURES = os.path.join(os.path.dirname(__file__), "fixtures", "ljd")

CADCODE_WHITE = "\n".join([
    "%",
    "O0851 (PATTERN 1 1210 X 2410 X 16.5 SHOPMATERIALS AVAILABLE HMRPB 16.5 WHITE CARCASE)",
    "(CADCODE 24.8.5: 2026-05-25 18:11:47)",
    "(PANEL SIZE X2410 Y1210 Z16.5)",
])


def _cabmaster(name):
    return f"%\r\nO1000 ( 2416.0 x 1219.0 x 18.0 {name.upper()} )\r\nM06 (APPLY VACUUM)\r\n"


def _copy_job(tmp_path, job):
    target = tmp_path / job
    shutil.copytree(os.path.join(FIXTURES, job), target)
    return target


def _nc_paths(folder):
    return sorted(str(p) for p in folder.iterdir() if p.suffix.lower() == ".nc")


def _write(folder, name, text):
    path = folder / name
    path.write_text(text, encoding="utf-8")
    return str(path)


def test_is_extra_side_file():
    assert is_extra_side_file("C:\\x\\Job_Warm_Oak_0001_Flip.nc")
    assert is_extra_side_file("job_0001_notnested.NC")
    assert not is_extra_side_file("Job_Warm_Oak_0001.nc")
    assert not is_extra_side_file("Flip_0001.nc")


def test_ljd_job_uses_ljd_materials(tmp_path):
    folder = _copy_job(tmp_path, "bond")
    materials, warnings = summarise_job_materials(_nc_paths(folder))
    assert warnings == []
    assert [(m["raw_name"], m["sheets"]) for m in materials] == [
        ("16mm DSW Carcase", 1),
        ("16mm Warm Oak", 2),
    ]
    assert materials[1]["edge_tapes"][0]["raw_name"] == "1mm Edging Warm Oak"


def test_ljd_materials_pass_event_validation(tmp_path):
    folder = _copy_job(tmp_path, "bond")
    materials, _ = summarise_job_materials(_nc_paths(folder))
    event = build_event("files_ready", "bond police za vanities", "BOND", materials=materials)
    assert event["materials"][1]["edge_tapes"] == materials[1]["edge_tapes"]


def test_broken_ljd_falls_back_to_pics(tmp_path):
    folder = _copy_job(tmp_path, "bond")
    for path in folder.iterdir():
        if path.suffix == ".ljd":
            path.write_text("<broken", encoding="utf-8")
    materials, warnings = summarise_job_materials(_nc_paths(folder))
    assert [(m["raw_name"], m["sheets"]) for m in materials] == [
        ("16mm DSW Carcase", 1),
        ("16mm Warm Oak", 2),
    ]
    assert all("edge_tapes" not in m for m in materials)
    # The first failed .ljd stops the .ljd source: one warning names it.
    assert len(warnings) == 1 and ".ljd materials not used" in warnings[0]


def test_no_label_files_uses_file_name_fallback_and_skips_flip(tmp_path):
    folder = _copy_job(tmp_path, "bond")
    for path in list(folder.iterdir()):
        if path.suffix != ".nc":
            path.unlink()
    materials, _ = summarise_job_materials(_nc_paths(folder))
    # 0001, 0001_Flip, 0002, 0002_Flip (Warm Oak) and 0001 (Carcase): Flip files add no sheets.
    assert [(m["code"], m["raw_name"], m["sheets"]) for m in materials] == [
        ("CARCASE", "Carcase", 1),
        ("OAK", "Oak", 2),
    ]


def test_cadcode_job_carries_header_description_as_raw_name(tmp_path):
    paths = [
        _write(tmp_path, "a_WHMR_1.nc", CADCODE_WHITE),
        _write(tmp_path, "a_WHMR_1_Flip.nc", CADCODE_WHITE),
    ]
    materials, _ = summarise_job_materials(paths)
    assert materials == [{
        "code": "WHMR",
        "description": "SHOPMATERIALS AVAILABLE HMRPB 16.5 WHITE CARCASE",
        "raw_name": "SHOPMATERIALS AVAILABLE HMRPB 16.5 WHITE CARCASE",
        "sheets": 1,
        "thickness_mm": 16.5,
        "width_mm": 1210,
        "length_mm": 2410,
    }]


def test_only_flip_files_gives_none(tmp_path):
    path = _write(tmp_path, "a_WHMR_1_Flip.nc", CADCODE_WHITE)
    assert summarise_job_materials([path]) == (None, [])


def test_svetkit_job(tmp_path):
    folder = _copy_job(tmp_path, "svetkit")
    materials, warnings = summarise_job_materials(_nc_paths(folder))
    assert warnings == []
    assert materials[0]["raw_name"] == "Navurban 18mm Tablelands"
    assert materials[0]["code"] == "Navrbn18mmTa"
    assert (materials[0]["sheets"], materials[0]["length_mm"], materials[0]["width_mm"]) == (1, 2416.0, 1219.0)


def test_unparseable_ljd_without_pics_uses_nc(tmp_path):
    _write(tmp_path, "Job_0001.ljd", "<broken")
    nc = _write(tmp_path, "Job_WHMR_0001.nc", _cabmaster("Job_WHMR_0001.nc"))
    materials, warnings = summarise_job_materials([nc])
    assert [(m["code"], m["raw_name"], m["sheets"]) for m in materials] == [("WHMR", "WHMR", 1)]
    assert any("Job_0001.ljd" in w for w in warnings)
