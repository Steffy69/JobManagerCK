"""Review fixes on feat/ljd-materials (2026-12-13).

1. A failed .ljd file or a .ljd / .nc sheet count mismatch drops the .ljd
   result; the job falls through to _pics.xml, then the .nc files.
2. "#ERR!" edge values set ``edges_incomplete`` on the material line.
3. Any per-file exception is a failed file, never ``materials: null``.
4. Each file is read once and fed to ``XMLPullParser``; XML safety stays.
5. Client-side server limits in ``ckops_events``.
"""

from __future__ import annotations

import logging
import os
import shutil

import pytest

import ljd_materials
from ckops_events import build_event, validate_event
from ljd_materials import LjdParseError, parse_ljd_file, summarise_ljd_job
from nc_materials import summarise_job_materials

FIXTURES = os.path.join(os.path.dirname(__file__), "fixtures", "ljd")
WARM_OAK = "16mm Warm Oak"


def _copy_job(tmp_path, job="bond"):
    target = tmp_path / job
    shutil.copytree(os.path.join(FIXTURES, job), target)
    return target


def _paths(folder, suffix):
    return sorted(str(p) for p in folder.iterdir() if p.suffix.lower() == suffix)


def _write(folder, name, text):
    path = folder / name
    path.write_text(text, encoding="utf-8")
    return str(path)


def _field(name, value):
    return f"<DataField><Name>{name}</Name><Type>Text</Type><Value><Text>{value}</Text></Value></DataField>"


def _ljd_part(sheet, material=WARM_OAK, quantity="1", **edges):
    fields = {"SheetName": sheet, "Material": material, "Thickness": "16", "Width": "700",
              "Length": "400", "Quantity": quantity, **edges}
    body = "".join(_field(n, v) for n, v in fields.items())
    return f"<LabelData>{body}</LabelData>"


def _ljd(*parts, prolog='<?xml version="1.0"?>\n'):
    return (prolog + '<LabelJobData><Plate><Width W="2416"/><Height H="1219"/></Plate>'
            + "".join(parts) + "</LabelJobData>")


def _summary_shape(materials):
    return [(m["raw_name"], m["sheets"], "edge_tapes" in m) for m in materials]


# -- 1. failed file or sheet mismatch: next source ---------------------------


def test_one_bad_ljd_drops_whole_ljd_result(tmp_path):
    good = _write(tmp_path, "J_M_0001.ljd", _ljd(_ljd_part("M_001", material="M")))
    bad = _write(tmp_path, "J_M_0002.ljd", "<LabelJobData>")
    materials, warnings = summarise_ljd_job([good, bad])
    assert materials is None
    assert any("J_M_0002.ljd" in w for w in warnings)
    assert any(".ljd materials not used" in w for w in warnings)


def test_one_bad_ljd_in_job_falls_back_to_pics(tmp_path):
    folder = _copy_job(tmp_path)
    _write(folder, "BONDLauVa_16mm_Matt_Doors_Warm_Oak_0002.ljd", "<broken")
    materials, warnings = summarise_job_materials(_paths(folder, ".nc"))
    # _pics.xml has both Warm Oak sheets but no edge data.
    assert _summary_shape(materials) == [("16mm DSW Carcase", 1, False), (WARM_OAK, 2, False)]
    assert any("Warm_Oak_0002.ljd" in w for w in warnings)


def test_missing_ljd_sheet_count_mismatch_falls_back_to_pics(tmp_path, caplog):
    folder = _copy_job(tmp_path)
    os.remove(folder / "BONDLauVa_16mm_Matt_Doors_Warm_Oak_0002.ljd")
    with caplog.at_level(logging.WARNING, logger="ljd_materials"):
        materials, warnings = summarise_job_materials(_paths(folder, ".nc"))
    assert _summary_shape(materials) == [("16mm DSW Carcase", 1, False), (WARM_OAK, 2, False)]
    mismatch = [w for w in warnings if "sheet count" in w]
    assert mismatch and "bondlauva_16mm_matt_doors_warm_oak: 1 .ljd sheets, 2 .nc sheets" in mismatch[0]
    assert any("sheet count" in r.getMessage() for r in caplog.records)


def test_extra_ljd_sheet_without_nc_is_a_mismatch(tmp_path):
    folder = _copy_job(tmp_path)
    _write(folder, "BONDLauVa_16mm_Black_0001.ljd", _ljd(_ljd_part("16mm Black_001", material="16mm Black")))
    materials, warnings = summarise_job_materials(_paths(folder, ".nc"))
    assert [m["raw_name"] for m in materials] == ["16mm DSW Carcase", WARM_OAK]
    assert any("sheet count" in w and "bondlauva_16mm_black: 1 .ljd sheets, 0 .nc sheets" in w for w in warnings)


def test_ljd_and_pics_both_bad_falls_back_to_nc(tmp_path):
    folder = _copy_job(tmp_path)
    os.remove(folder / "BONDLauVa_16mm_Matt_Doors_Warm_Oak_0002.ljd")
    for pics in folder.glob("*_pics.xml"):
        pics.write_text("<broken", encoding="utf-8")
    materials, _ = summarise_job_materials(_paths(folder, ".nc"))
    assert [(m["code"], m["sheets"]) for m in materials] == [("CARCASE", 1), ("OAK", 2)]


def test_matching_counts_keep_ljd_result(tmp_path):
    folder = _copy_job(tmp_path)
    materials, warnings = summarise_job_materials(_paths(folder, ".nc"))
    assert warnings == []
    assert _summary_shape(materials) == [("16mm DSW Carcase", 1, False), (WARM_OAK, 2, True)]


def test_summarise_ljd_job_without_nc_paths_skips_count_check(tmp_path):
    path = _write(tmp_path, "J_M_0001.ljd", _ljd(_ljd_part("M_001", material="M")))
    materials, _ = summarise_ljd_job([path])
    assert materials[0]["sheets"] == 1


# -- 2. "#ERR!" edge values ----------------------------------------------------


def test_error_edges_set_edges_incomplete_piece_count(tmp_path):
    path = _write(tmp_path, "j.ljd", _ljd(
        _ljd_part("M_001", quantity="3", **{"Label Edge Material Top": "#ERR!",
                                            "Label Edge Material Bottom": "T"}),
        _ljd_part("M_001", **{"Label Edge Material Left": "#ERR!", "Label Edge Material Right": "#ERR!"}),
        _ljd_part("M_001", **{"Label Edge Material Top": "T"}),
    ))
    materials, _ = summarise_ljd_job([path])
    assert materials[0]["edges_incomplete"] == 4
    assert [t["raw_name"] for t in materials[0]["edge_tapes"]] == ["T"]


def test_no_error_edges_no_edges_incomplete_key(tmp_path):
    path = _write(tmp_path, "j.ljd", _ljd(_ljd_part("M_001", **{"Label Edge Material Top": "T"})))
    assert "edges_incomplete" not in summarise_ljd_job([path])[0][0]


def test_edges_incomplete_passes_event_validation(tmp_path):
    path = _write(tmp_path, "j.ljd", _ljd(_ljd_part("M_001", **{"Label Edge Material Top": "#ERR!"})))
    materials, _ = summarise_ljd_job([path])
    event = build_event("files_ready", "a/b", "Job", materials=materials)
    assert event["materials"][0]["edges_incomplete"] == 1


# -- 3. any per-file exception is a failed file ---------------------------------


def test_bogus_encoding_is_a_parse_error(tmp_path):
    path = _write(tmp_path, "j.ljd", _ljd(_ljd_part("M_001"), prolog='<?xml version="1.0" encoding="bogus"?>'))
    with pytest.raises(LjdParseError) as info:
        parse_ljd_file(path)
    assert "j.ljd" in str(info.value)


def test_bogus_encoding_ljd_does_not_null_the_job(tmp_path):
    folder = _copy_job(tmp_path)
    _write(folder, "BONDLauVa_16mm_Matt_Doors_Warm_Oak_0001.ljd",
           _ljd(_ljd_part("16mm Warm Oak_001"), prolog='<?xml version="1.0" encoding="bogus"?>'))
    materials, _ = summarise_job_materials(_paths(folder, ".nc"))
    assert _summary_shape(materials) == [("16mm DSW Carcase", 1, False), (WARM_OAK, 2, False)]


def test_unexpected_error_in_part_parse_is_a_failed_file(tmp_path, monkeypatch):
    path = _write(tmp_path, "j.ljd", _ljd(_ljd_part("M_001")))

    def boom(_fields):
        raise RuntimeError("bad part")

    monkeypatch.setattr(ljd_materials, "_parse_part", boom)
    materials, warnings = summarise_ljd_job([path])
    assert materials is None
    assert any("j.ljd" in w and "RuntimeError" in w for w in warnings)


def test_unexpected_error_in_pics_parse_is_a_failed_file(tmp_path, monkeypatch):
    folder = _copy_job(tmp_path)
    pics = sorted(str(p) for p in folder.glob("*_pics.xml"))

    def boom(_elem):
        raise RuntimeError("bad plate")

    monkeypatch.setattr(ljd_materials, "_plate_dims", boom)
    materials, warnings = ljd_materials.summarise_pics_job(pics)
    assert materials is None
    assert warnings and "RuntimeError" in warnings[0]


# -- 4. one read per file, XMLPullParser, XML safety -------------------------------


def test_parse_does_not_use_iterparse(tmp_path, monkeypatch):
    path = _write(tmp_path, "j.ljd", _ljd(_ljd_part("M_001")))

    def no_iterparse(*_args, **_kwargs):
        raise AssertionError("iterparse must not be used")

    monkeypatch.setattr(ljd_materials.ET, "iterparse", no_iterparse)
    assert len(parse_ljd_file(path).parts) == 1


def test_parse_reads_file_in_one_read_call(tmp_path, monkeypatch):
    path = _write(tmp_path, "j.ljd", _ljd(*(_ljd_part(f"M_{i:03}") for i in range(50))))
    calls = []
    real_open = open

    class CountingFile:
        def __init__(self, handle):
            self._handle = handle

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            self._handle.close()

        def fileno(self):
            return self._handle.fileno()

        def read(self, *args):
            calls.append(args)
            return self._handle.read(*args)

    def counting_open(file, mode="r", *args, **kwargs):
        return CountingFile(real_open(file, mode, *args, **kwargs))

    monkeypatch.setattr(ljd_materials, "open", counting_open, raising=False)
    assert len(parse_ljd_file(path).parts) == 50
    assert len(calls) == 1


def test_parse_large_file_fed_in_chunks(tmp_path, monkeypatch):
    monkeypatch.setattr(ljd_materials, "FEED_CHUNK_BYTES", 64)
    path = _write(tmp_path, "j.ljd", _ljd(*(_ljd_part(f"M_{i:03}") for i in range(20))))
    assert len(parse_ljd_file(path).parts) == 20


def test_parse_empty_file_is_a_parse_error(tmp_path):
    with pytest.raises(LjdParseError):
        parse_ljd_file(_write(tmp_path, "j.ljd", ""))


def test_entity_expansion_bomb_is_refused(tmp_path):
    entities = '<!ENTITY a "aaaaaaaaaa">' + "".join(
        f'<!ENTITY {chr(98 + i)} "' + f"&{chr(97 + i)};" * 10 + '">' for i in range(9)
    )
    text = f'<?xml version="1.0"?><!DOCTYPE LabelJobData [{entities}]><LabelJobData><x>&j;</x></LabelJobData>'
    with pytest.raises(LjdParseError):
        parse_ljd_file(_write(tmp_path, "j.ljd", text))


def test_external_entity_is_not_loaded(tmp_path):
    secret = _write(tmp_path, "secret.txt", "SECRET")
    uri = "file:///" + secret.replace("\\", "/")
    text = (f'<?xml version="1.0"?><!DOCTYPE LabelJobData [<!ENTITY e SYSTEM "{uri}">]>'
            + _ljd(_ljd_part("&e;"), prolog=""))
    try:
        sheet = parse_ljd_file(_write(tmp_path, "j.ljd", text))
    except LjdParseError:
        return
    assert all("SECRET" not in p.sheet_name for p in sheet.parts)


# -- 5. client-side server limits ----------------------------------------------------


def _material(**overrides):
    base = {"code": "C", "description": "D", "sheets": 1, "thickness_mm": 16,
            "width_mm": 1219, "length_mm": 2416}
    return {**base, **overrides}


def _event(materials):
    return {"event_id": "e", "jmck_ref": "a/b", "co_job_id": None, "job_name": "J",
            "customer": None, "stage": "files_ready",
            "occurred_at": "2026-12-13T10:00:00+10:00", "materials": materials}


def test_build_event_truncates_long_raw_names():
    material = _material(raw_name="M" * 250,
                         edge_tapes=[{"raw_name": "T" * 250, "edges": 1, "length_mm": 1.0}])
    event = build_event("files_ready", "a/b", "Job", materials=[material])
    assert event["materials"][0]["raw_name"] == "M" * 200
    assert event["materials"][0]["edge_tapes"][0]["raw_name"] == "T" * 200
    assert len(material["raw_name"]) == 250  # caller's dict not changed


def test_build_event_keeps_50_longest_edge_tapes_in_order(caplog):
    tapes = [{"raw_name": f"T{i}", "edges": 1, "length_mm": float(i)} for i in range(1, 61)]
    tapes.append({"raw_name": "NONE", "edges": 1, "length_mm": None})
    with caplog.at_level(logging.WARNING, logger="ckops_events"):
        event = build_event("files_ready", "a/b", "Job", materials=[_material(edge_tapes=tapes)])
    kept = event["materials"][0]["edge_tapes"]
    assert [t["raw_name"] for t in kept] == [f"T{i}" for i in range(11, 61)]
    assert any("edge tapes" in r.getMessage() for r in caplog.records)


def test_validate_rejects_over_limit_material():
    too_long = _material(raw_name="M" * 201)
    too_many = _material(edge_tapes=[{"raw_name": "T", "edges": 1, "length_mm": None}] * 51)
    assert validate_event(_event([too_long])) != ()
    assert validate_event(_event([too_many])) != ()


def test_validate_edge_tape_edges_zero_ok_negative_rejected():
    zero = _material(edge_tapes=[{"raw_name": "T", "edges": 0, "length_mm": None}])
    negative = _material(edge_tapes=[{"raw_name": "T", "edges": -1, "length_mm": None}])
    assert validate_event(_event([zero])) == ()
    assert validate_event(_event([negative])) != ()


def test_validate_blank_edge_tape_raw_name_rejected():
    blank = _material(edge_tapes=[{"raw_name": "   ", "edges": 1, "length_mm": None}])
    assert validate_event(_event([blank])) != ()


@pytest.mark.parametrize("value, ok", [(0, True), (3, True), (-1, False), (True, False), ("2", False), (1.5, False)])
def test_validate_edges_incomplete(value, ok):
    assert (validate_event(_event([_material(edges_incomplete=value)])) == ()) is ok
