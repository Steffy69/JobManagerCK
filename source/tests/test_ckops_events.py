"""Tests for source/ckops_events.py."""

from __future__ import annotations

import pytest

from ckops_events import (
    EVENT_KEYS,
    STAGES,
    build_event,
    compute_jmck_ref,
    default_event_id,
    validate_event,
)


def _material(**overrides):
    base = {
        "code": "WHMR16",
        "description": "White HMR 16mm",
        "sheets": 3,
        "thickness_mm": 16,
        "width_mm": 1830,
        "length_mm": 3600,
    }
    return {**base, **overrides}


# -- compute_jmck_ref -------------------------------------------------------

@pytest.mark.parametrize("path, expected", [
    (r"S:\Jobs\Cabinetry Online\Smith Kitchen-12345",
     "cabinetry online/smith kitchen-12345"),
    (r"S:\Jobs\Custom Design\Jones Reno", "custom design/jones reno"),
    (r"s:\jobs\Custom Design\Jones Reno\\", "custom design/jones reno"),
    (r"S:/Jobs/Custom Design/Jones Reno", "custom design/jones reno"),
    (r"S:\Jobs\Printed\Smith Kitchen-12345", "smith kitchen-12345"),
    (r"S:\Jobs\PRINTED\Sub\Job A", "sub/job a"),
    (r"S:\Jobs\Custom Design\Printed Job", "custom design/printed job"),
])
def test_compute_ref_inside_root(path, expected):
    assert compute_jmck_ref(path) == expected


@pytest.mark.parametrize("path", [
    r"C:\Users\marinko\Desktop\Dropped Job",
    r"S:\Jobs",
    r"S:\Jobs\\",
    r"S:\Jobs\Printed",
    r"S:\JobsArchive\Job",
    r"\\server\share\Jobs\Job",
    "",
    "   ",
    None,
])
def test_compute_ref_outside_root_is_none(path):
    assert compute_jmck_ref(path) is None


def test_compute_ref_custom_root():
    assert compute_jmck_ref(r"D:\Work\A\B", jobs_root=r"D:\Work") == "a/b"


def test_compute_ref_ignores_dot_segments():
    assert compute_jmck_ref(
        r"S:\Jobs\Custom Design\..\Custom Design\Job"
    ) == "custom design/job"
    assert compute_jmck_ref(r"S:\Jobs\..\Other\Job") is None


# -- build_event -------------------------------------------------------------

def test_build_event_shape_and_defaults():
    event = build_event("labels_printed", "custom design/job", "Job")
    assert set(event) == EVENT_KEYS
    assert event["stage"] == "labels_printed"
    assert event["co_job_id"] is None
    assert event["customer"] is None
    assert event["materials"] is None
    assert event["event_id"] == default_event_id(
        "custom design/job", "labels_printed"
    )
    assert event["occurred_at"].endswith("+00:00")
    assert validate_event(event) == ()


def test_default_event_id_is_deterministic_and_distinct():
    a = default_event_id("x/y", "files_ready")
    assert a == default_event_id("x/y", "files_ready")
    assert a != default_event_id("x/y", "files_on_usb")
    assert a != default_event_id("x/z", "files_ready")


def test_build_event_files_ready_with_materials_copies_list():
    materials = [_material()]
    event = build_event(
        "files_ready", "cabinetry online/a-1", "A-1",
        co_job_id="1", materials=materials,
        occurred_at="2026-12-12T08:00:00+10:00", event_id="e-1",
    )
    assert event["materials"] == materials
    assert event["materials"] is not materials
    assert event["materials"][0] is not materials[0]
    assert event["event_id"] == "e-1"
    assert event["co_job_id"] == "1"


def test_build_event_files_ready_null_materials_ok():
    event = build_event("files_ready", "a/b", "B", materials=None)
    assert event["materials"] is None


@pytest.mark.parametrize("kwargs", [
    {"stage": "bogus"},
    {"jmck_ref": "A/B"},
    {"jmck_ref": ""},
    {"job_name": ""},
    {"occurred_at": "2026-12-12T08:00:00"},
    {"occurred_at": "yesterday"},
    {"stage": "labels_printed", "materials": [_material()]},
])
def test_build_event_rejects_bad_input(kwargs):
    args = {"stage": "files_ready", "jmck_ref": "a/b", "job_name": "B"}
    args.update(kwargs)
    with pytest.raises(ValueError):
        build_event(args.pop("stage"), args.pop("jmck_ref"),
                    args.pop("job_name"), **args)


# -- validate_event ----------------------------------------------------------

def _valid_event(**overrides):
    event = build_event(
        "files_ready", "a/b", "B", materials=[_material()],
        occurred_at="2026-12-12T08:00:00Z",
    )
    return {**event, **overrides}


def test_validate_accepts_z_suffix_and_all_stages():
    assert validate_event(_valid_event()) == ()
    for stage in STAGES:
        event = build_event(stage, "a/b", "B")
        assert validate_event(event) == ()


@pytest.mark.parametrize("event", [
    None,
    [],
    "text",
])
def test_validate_non_object(event):
    assert validate_event(event) == ("event must be an object",)


def test_validate_missing_and_extra_keys():
    event = _valid_event()
    del event["customer"]
    event["api_key"] = "secret"
    errors = validate_event(event)
    assert any("missing keys" in e for e in errors)
    assert any("unknown keys" in e for e in errors)
    assert all("secret" not in e for e in errors)


@pytest.mark.parametrize("overrides", [
    {"event_id": ""},
    {"event_id": 5},
    {"jmck_ref": "a\\b"},
    {"jmck_ref": "/a/b"},
    {"co_job_id": ""},
    {"co_job_id": 123},
    {"customer": 7},
    {"materials": "x"},
    {"materials": [_material(sheets=0)]},
    {"materials": [_material(sheets=True)]},
    {"materials": [_material(code="")]},
    {"materials": [_material(description=None)]},
    {"materials": [_material(width_mm="1830")]},
    {"materials": [_material(thickness_mm=-1)]},
    {"materials": [{"code": "X"}]},
    {"materials": [_material(extra=1)]},
    {"materials": ["x"]},
])
def test_validate_rejects(overrides):
    assert validate_event(_valid_event(**overrides)) != ()


def test_validate_material_null_dimensions_ok():
    material = _material(thickness_mm=None, width_mm=None, length_mm=None)
    assert validate_event(_valid_event(materials=[material])) == ()


def test_validate_empty_materials_list_ok():
    assert validate_event(_valid_event(materials=[])) == ()


# -- raw_name and edge_tapes (materials catalog Build A) --------------------


def test_validate_material_with_raw_name_and_edge_tapes_ok():
    material = _material(
        raw_name="16mm Warm Oak",
        edge_tapes=[
            {"raw_name": "1mm Edging Warm Oak", "edges": 14, "length_mm": 7665.0},
            {"raw_name": "2mm Edging Black", "edges": 1, "length_mm": None},
        ],
    )
    assert validate_event(_valid_event(materials=[material])) == ()


def test_validate_material_without_raw_name_still_ok():
    # Events queued by v2.3.0 have no raw_name; they must stay valid in the outbox.
    assert validate_event(_valid_event(materials=[_material()])) == ()


@pytest.mark.parametrize("overrides", [
    {"raw_name": ""},
    {"raw_name": 5},
    {"raw_name": None},
    {"edge_tapes": "x"},
    {"edge_tapes": ["x"]},
    {"edge_tapes": [{"raw_name": "", "edges": 1, "length_mm": None}]},
    {"edge_tapes": [{"raw_name": "T", "edges": -1, "length_mm": None}]},
    {"edge_tapes": [{"raw_name": "T", "edges": True, "length_mm": None}]},
    {"edge_tapes": [{"raw_name": "T", "edges": 1, "length_mm": 0}]},
    {"edge_tapes": [{"raw_name": "T", "edges": 1}]},
    {"edge_tapes": [{"raw_name": "T", "edges": 1, "length_mm": None, "x": 1}]},
])
def test_validate_rejects_bad_raw_name_or_edge_tapes(overrides):
    assert validate_event(_valid_event(materials=[_material(**overrides)])) != ()


def test_build_event_copies_edge_tapes():
    tapes = [{"raw_name": "T", "edges": 2, "length_mm": 10.0}]
    material = _material(raw_name="M", edge_tapes=tapes)
    event = build_event("files_ready", "a/b", "Job", materials=[material])
    tapes[0]["edges"] = 99
    assert event["materials"][0]["edge_tapes"] == [{"raw_name": "T", "edges": 2, "length_mm": 10.0}]


# -- server field limits (CK OPS backend/app/schemas/ingest.py) -------------


def test_build_event_cuts_long_description():
    event = build_event("files_ready", "a/b", "Job",
                        materials=[_material(description="d" * 1509)])
    assert event["materials"][0]["description"] == "d" * 1000


def test_build_event_drops_line_with_long_code(caplog):
    long_code = "C" * 150
    with caplog.at_level("WARNING", logger="ckops_events"):
        event = build_event("files_ready", "a/b", "Job",
                            materials=[_material(code=long_code), _material()])
    assert [m["code"] for m in event["materials"]] == ["WHMR16"]
    assert any("code" in r.getMessage() for r in caplog.records)


@pytest.mark.parametrize("overrides", [
    {"materials": [_material(code="C" * 101)]},
    {"materials": [_material(description="d" * 1001)]},
    {"materials": [_material(sheets=501)]},
    {"materials": [_material()] * 501},
])
def test_validate_rejects_values_over_server_limits(overrides):
    assert validate_event(_valid_event(**overrides)) != ()


def test_validate_accepts_values_at_server_limits():
    material = _material(code="C" * 100, description="d" * 1000, sheets=500)
    assert validate_event(_valid_event(materials=[material] * 500)) == ()


def test_limits_match_ckops_ingest_schema():
    import os
    import re

    import ckops_events

    schema = os.path.join(
        os.path.dirname(__file__), "..", "..", "..",
        "CK OPS", "Continental-Kitchens", "backend", "app", "schemas", "ingest.py",
    )
    if not os.path.exists(schema):
        pytest.skip("CK OPS repo not checked out next to JobManagerCK")
    with open(schema, encoding="utf-8") as handle:
        text = handle.read()

    def constant(name):
        return int(re.search(rf"^{name} = ([\d_]+)", text, re.M).group(1).replace("_", ""))

    def field_max(field):
        match = re.search(rf"^    {field}: [^\n]*max_length=(\d+)", text, re.M)
        return int(match.group(1))

    assert ckops_events.MAX_MATERIALS_PER_EVENT == constant("MAX_MATERIALS_PER_EVENT")
    assert ckops_events.MAX_SHEETS_PER_LINE == constant("MAX_SHEETS_PER_LINE")
    assert ckops_events.MAX_EDGE_TAPES_PER_MATERIAL == constant("MAX_EDGE_TAPES_PER_MATERIAL")
    assert ckops_events.MAX_CODE_CHARS == field_max("code")
    assert ckops_events.MAX_DESCRIPTION_CHARS == field_max("description")
    assert ckops_events.MAX_RAW_NAME_CHARS == field_max("raw_name")
    assert ckops_events.MAX_EDGE_LENGTH_MM == constant("MAX_EDGE_LENGTH_MM")


# -- co_job_id and material bounds (same verdict as the CK OPS schema) ------


@pytest.mark.parametrize("co_job_id", ["12345 - Copy", "12345A", "1234567890", " 123", "١٢٣"])
def test_validate_rejects_non_digit_co_job_id(co_job_id):
    assert validate_event(_valid_event(co_job_id=co_job_id)) != ()


@pytest.mark.parametrize("co_job_id", [None, "1", "123456789"])
def test_validate_accepts_digit_co_job_id(co_job_id):
    assert validate_event(_valid_event(co_job_id=co_job_id)) == ()


def _tape(**overrides):
    return {"raw_name": "T", "edges": 1, "length_mm": 10.0, **overrides}


# (overrides for one material line, server accepts?) — each limit and limit + 1.
_BOUNDARY_MATERIALS = [
    ({}, True),
    ({"thickness_mm": 1000}, True),
    ({"thickness_mm": 1000.5}, False),
    ({"width_mm": 100000}, True),
    ({"width_mm": 100001}, False),
    ({"length_mm": 100000}, True),
    ({"length_mm": 100001}, False),
    ({"edges_incomplete": 1_000_000}, True),
    ({"edges_incomplete": 1_000_001}, False),
    ({"edge_tapes": [_tape(edges=1_000_000)]}, True),
    ({"edge_tapes": [_tape(edges=1_000_001)]}, False),
    ({"edge_tapes": [_tape(length_mm=5_000_000)]}, True),
    ({"edge_tapes": [_tape(length_mm=5_000_001)]}, False),
    ({"edge_tapes": [_tape(raw_name="\u200b")]}, False),
    ({"code": "\u200b"}, False),
    ({"code": " \u202e\t"}, False),
    ({"code": "W\u200bH"}, True),
]


@pytest.mark.parametrize("overrides, accepted", _BOUNDARY_MATERIALS)
def test_validate_material_bounds(overrides, accepted):
    event = _valid_event(materials=[_material(**overrides)])
    assert (validate_event(event) == ()) is accepted


def _ckops_backend():
    import os

    backend = os.path.join(
        os.path.dirname(__file__), "..", "..", "..",
        "CK OPS", "Continental-Kitchens", "backend",
    )
    python = os.path.join(backend, ".venv", "Scripts", "python.exe")
    if not os.path.exists(python):
        pytest.skip("CK OPS backend venv not found next to JobManagerCK")
    return backend, python


_SERVER_VERDICT = """
import json, sys
from pydantic import ValidationError
from app.schemas.ingest import IngestEvent
out = []
for event in json.load(sys.stdin):
    try:
        IngestEvent.model_validate(event)
        out.append(True)
    except ValidationError:
        out.append(False)
print(json.dumps(out))
"""


def test_client_verdict_matches_ckops_ingest_schema():
    """Every sample event: validate_event and the real IngestEvent agree."""
    import json
    import os
    import secrets
    import subprocess
    from datetime import datetime, timezone

    backend, python = _ckops_backend()
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    base = build_event("files_ready", "cabinetry online/smith", "Smith",
                       materials=[_material()], occurred_at=now)
    events = [
        {**base, "materials": [_material(**overrides)]}
        for overrides, _ in _BOUNDARY_MATERIALS
    ] + [
        {**base, "co_job_id": value}
        for value in ("12345", "123456789", "1234567890", "12345 - Copy", "12345A")
    ]
    env = {
        **os.environ,
        # Throwaway values: the schema import needs settings, not a database.
        "DATABASE_URL": "postgresql://contract-test@127.0.0.1:1/none",
        "SECRET_KEY": "contract-test-" + secrets.token_hex(32),
        "CKOPS_ENV_FILE": os.path.join(backend, "no-such.env"),
        "CO_AUTO_SYNC_ENABLED": "false",
    }
    run = subprocess.run(
        [python, "-c", _SERVER_VERDICT], cwd=backend, env=env,
        input=json.dumps(events), capture_output=True, text=True, timeout=60,
    )
    assert run.returncode == 0, run.stderr[-2000:]
    server = json.loads(run.stdout)
    client = [validate_event(e) == () for e in events]
    assert client == server


def test_split_valid_materials_drops_only_bad_lines():
    from ckops_events import split_valid_materials

    lines = [_material(), _material(code="X", width_mm=100001), _material(code="Y")]
    valid, dropped = split_valid_materials(lines)
    assert [m["code"] for m in valid] == ["WHMR16", "Y"]
    assert dropped == [1]
    assert lines[1]["width_mm"] == 100001  # input not changed


# -- edge tape caps per event (audit r5-1) -------------------------------------


def _taped(n_materials, names_per_material, prefix="T"):
    return [
        _material(code=f"C{m:03d}", edge_tapes=[
            {"raw_name": f"{prefix}{m:03d}-{t:02d}", "edges": 1, "length_mm": 100}
            for t in range(names_per_material)
        ])
        for m in range(n_materials)
    ]


def test_edge_tape_caps_are_inside_server_budget():
    from ckops_events import MAX_DISTINCT_EDGE_TAPES_PER_EVENT

    assert MAX_DISTINCT_EDGE_TAPES_PER_EVENT <= 200


def test_edge_tape_cap_reason_none_for_normal_job():
    from ckops_events import edge_tape_cap_reason

    assert edge_tape_cap_reason(_taped(20, 5)) is None
    assert edge_tape_cap_reason([_material()]) is None
    assert edge_tape_cap_reason(None) is None


def test_edge_tape_cap_reason_for_too_many_names():
    from ckops_events import edge_tape_cap_reason

    reason = edge_tape_cap_reason(_taped(500, 45))
    assert reason is not None and "edge tape" in reason


def test_edge_tape_cap_reason_for_too_many_tapes_with_few_names():
    from ckops_events import MAX_EDGE_TAPES_PER_EVENT, edge_tape_cap_reason

    materials = [
        _material(code=f"C{m:03d}", edge_tapes=[
            {"raw_name": f"T{t:02d}", "edges": 1, "length_mm": 100}
            for t in range(50)
        ])
        for m in range(MAX_EDGE_TAPES_PER_EVENT // 50 + 1)
    ]
    assert edge_tape_cap_reason(materials) is not None
