"""Tests for source/material_resolver.py — 1:1 with the 10 non-override JS cases."""

from __future__ import annotations

import json

import pytest

import material_resolver
from material_resolver import (
    build_material_groups,
    canonical_materials_path,
    load_canonical_materials,
    normalise_material,
    propose_code_for_decor,
    resolve_material,
)


def test_resolves_known_carcass_material_to_whmr():
    r = resolve_material("SHOPMATERIALS AVAILABLE HMRPB 16.5 WHITE CARCASE")
    assert r["status"] == "resolved"
    assert r["code"] == "WHMR"
    assert r["group"] == "carcass"
    assert r["needs_review"] is False


def test_resolves_known_non_carcass_material_and_keeps_parts():
    r = resolve_material("POLYTEC SOLIDSHEEN MRMDF 16.5 POLAR WHITE")
    assert r["code"] == "PWS"
    assert r["group"] == "non-carcass"
    assert r["substrate"] == "MRMDF"
    assert r["thickness"] == 16.5
    assert r["decor"] == "POLAR WHITE"


def test_normalisation_makes_casing_and_spacing_irrelevant():
    a = resolve_material("LAMINEX NATURAL MRMDF 16.5 SUBLIME TEAK")
    b = resolve_material("  laminex   natural mrmdf 16.5 sublime teak ")
    assert a["code"] == b["code"]
    assert a["status"] != "unknown"


def test_16_5_and_18_5_of_same_decor_are_not_merged():
    t16 = normalise_material("LAMINEX NATURAL MRMDF 16.5 SUBLIME TEAK")
    t18 = normalise_material("LAMINEX NATURAL MRMDF 18.5 SUBLIME TEAK")
    assert t16 != t18


def test_contested_code_comes_back_needs_review_with_proposed_code():
    r = resolve_material("FLEXIPANEL RUSTIC MRMDF 16.5 BLACK")
    assert r["status"] == "needs_review"
    assert r["needs_review"] is True
    assert r["code"] == "BLACK_RUSTIC"
    assert r["reason"]


def test_blackuw_stays_with_material_its_letters_mean():
    r = resolve_material("FLEXIPANEL URBANWOOD MRMDF 16.5 BLACK")
    assert r["status"] == "resolved"
    assert r["code"] == "BLACKUW"
    assert r["needs_review"] is False


def test_wmdf_is_intentional_shared_code_no_review_for_either_side():
    carcase = resolve_material("SHOPMATERIALS AVAILABLE MRMDF 16.5 WHITE CARCASE")
    paint_grade = resolve_material("SHOPMATERIALS SATIN MRMDF 18.5 PAINT GRADE MDF")
    assert carcase["code"] == "WMDF"
    assert carcase["needs_review"] is False
    assert paint_grade["code"] == "WMDF"
    assert paint_grade["needs_review"] is False


def test_unseen_material_is_unknown_flagged_with_proposed_code():
    r = resolve_material("POLYTEC SOMENEW MRMDF 16.5 GALACTIC MAUVE")
    assert r["status"] == "unknown"
    assert r["needs_review"] is True
    assert r["code"] == propose_code_for_decor("GALACTIC MAUVE")
    assert r["decor"] == "GALACTIC MAUVE"
    assert r["substrate"] == "MRMDF"
    assert r["thickness"] == 16.5
    assert r["group"] is None  # classify.js is not ported
    assert r["reason"]


def test_propose_code_for_decor_shortens_sensibly_and_stays_short():
    assert propose_code_for_decor("SUBLIME TEAK") == "SublmTeak"
    assert propose_code_for_decor("BLACK") == "Black"
    assert len(propose_code_for_decor("SOME VERY LONG DECOR NAME HERE")) <= 12
    assert propose_code_for_decor("") == "NEW"


def test_build_material_groups_collapses_sheets_to_one_decision_per_material():
    headers = [
        {"material_raw": "SHOPMATERIALS AVAILABLE HMRPB 16.5 WHITE CARCASE", "sheet_number": 1},
        {"material_raw": "SHOPMATERIALS AVAILABLE HMRPB 16.5 WHITE CARCASE", "sheet_number": 2},
        {"material_raw": "SHOPMATERIALS AVAILABLE HMRPB 16.5 WHITE CARCASE", "sheet_number": 3},
        {"material_raw": "LAMINEX NATURAL MRMDF 16.5 SUBLIME TEAK", "sheet_number": 1},
    ]
    groups = build_material_groups(headers)
    assert len(groups) == 2
    whmr = next(g for g in groups if g["code"] == "WHMR")
    assert whmr["sheet_count"] == 3
    assert whmr["sheet_numbers"] == [1, 2, 3]


# -- Python-only: JSON loading --------------------------------------------


def test_bundled_json_loads_all_materials():
    index = load_canonical_materials()
    with open(canonical_materials_path(), encoding="utf-8") as handle:
        data = json.load(handle)
    assert len(index) == data["materialCount"] == 77


def test_meipass_path_is_used_when_frozen(monkeypatch, tmp_path):
    monkeypatch.setattr(material_resolver.sys, "_MEIPASS", str(tmp_path), raising=False)
    assert canonical_materials_path() == str(tmp_path / "data" / "canonical_materials.json")


def test_missing_json_logs_error_and_resolves_unknown(monkeypatch, tmp_path, caplog):
    monkeypatch.setattr(material_resolver, "_index", None)
    monkeypatch.setattr(
        material_resolver, "canonical_materials_path", lambda: str(tmp_path / "missing.json")
    )
    with caplog.at_level("ERROR", logger="material_resolver"):
        r = resolve_material("SHOPMATERIALS AVAILABLE HMRPB 16.5 WHITE CARCASE")
    assert r["status"] == "unknown"
    assert "Cannot load canonical materials map" in caplog.text
    monkeypatch.setattr(material_resolver, "_index", None)


def test_malformed_json_raises_value_error(tmp_path):
    bad = tmp_path / "bad.json"
    bad.write_text('{"materials": 5}', encoding="utf-8")
    with pytest.raises(ValueError):
        load_canonical_materials(str(bad))
