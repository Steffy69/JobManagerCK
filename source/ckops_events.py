"""CK OPS ingest event helpers for JobManagerCK.

Pure functions, no I/O, no Qt. Safe to call from any thread.

Frozen interface (Phase E, U2):
    compute_jmck_ref(job_path, jobs_root=JOBS_ROOT) -> str | None
    build_event(stage, jmck_ref, job_name, *, co_job_id=None, customer=None,
                materials=None, occurred_at=None, event_id=None) -> dict
    validate_event(event) -> tuple[str, ...]   # empty tuple = valid
    split_valid_materials(materials) -> (valid_lines, dropped_indexes)
    edge_tape_cap_reason(materials) -> str | None

Event shape (ingest contract, see the Phase E build plan):
    {event_id, jmck_ref, co_job_id|null, job_name, customer|null, stage,
     occurred_at (ISO 8601 with timezone), materials|null}
``materials`` is a list only on ``files_ready``; it is ``None`` otherwise.

Material line: {code, description, sheets, thickness_mm, width_mm,
length_mm} plus the optional keys ``raw_name`` (material name as written
in the job files), ``edge_tapes`` (list of {raw_name, edges,
length_mm|null}, only when the job's label files name edge tapes) and
``edges_incomplete`` (int >= 0: pieces with an edge whose tape name is a
CabMaster error value such as ``#ERR!``; their tape is not in
``edge_tapes``). The optional keys keep events queued by older versions valid.

Server limits (CK OPS ``schemas/ingest.py``) are applied when an event is
built: ``raw_name`` (material and edge tape) is cut to
``MAX_RAW_NAME_CHARS`` and ``description`` to ``MAX_DESCRIPTION_CHARS``; a
line whose ``code`` is over ``MAX_CODE_CHARS`` is dropped with a log warning
(a cut code could match the wrong stock item); more than ``MAX_EDGE_TAPES_PER_MATERIAL`` edge tapes
keeps the longest ones (``length_mm``; null counts as shortest), in their
first order, with a log warning. ``validate_event`` rejects lines over the
limits, so a hand-made event cannot get a 422 for the whole batch. It also
applies the server's other rules: ``co_job_id`` is 1-9 digits or null, the
dimension, edge and edge-length bounds, and a ``code`` or edge tape
``raw_name`` must not be blank after control and zero-width characters
are removed. The test suite compares the verdicts with the real CK OPS schema.
"""

from __future__ import annotations

import logging
import ntpath
import re
import unicodedata
import uuid
from datetime import datetime, timezone
from typing import Any, Optional

logger = logging.getLogger(__name__)

JOBS_ROOT = r"S:\Jobs"
PRINTED_SEGMENT = "printed"

STAGE_FILES_READY = "files_ready"
STAGE_LABELS_PRINTED = "labels_printed"
STAGE_FILES_ON_USB = "files_on_usb"
STAGES: tuple[str, ...] = (
    STAGE_FILES_READY,
    STAGE_LABELS_PRINTED,
    STAGE_FILES_ON_USB,
)

EVENT_KEYS: frozenset[str] = frozenset({
    "event_id",
    "jmck_ref",
    "co_job_id",
    "job_name",
    "customer",
    "stage",
    "occurred_at",
    "materials",
})

MATERIAL_KEYS: frozenset[str] = frozenset({
    "code",
    "description",
    "sheets",
    "thickness_mm",
    "width_mm",
    "length_mm",
})
OPTIONAL_MATERIAL_KEYS: frozenset[str] = frozenset({"raw_name", "edge_tapes", "edges_incomplete"})
EDGE_TAPE_KEYS: frozenset[str] = frozenset({"raw_name", "edges", "length_mm"})
_MATERIAL_DIMENSION_KEYS = ("thickness_mm", "width_mm", "length_mm")
# CK OPS server limits (backend/app/schemas/ingest.py). Over-limit values
# get a 422 and park the event, so the client must never send them.
MAX_RAW_NAME_CHARS = 200
MAX_EDGE_TAPES_PER_MATERIAL = 50
MAX_CODE_CHARS = 100
MAX_DESCRIPTION_CHARS = 1000
MAX_SHEETS_PER_LINE = 500
MAX_MATERIALS_PER_EVENT = 500
MAX_THICKNESS_MM = 1000
MAX_SHEET_SIDE_MM = 100_000  # width_mm and length_mm
MAX_EDGES = 1_000_000  # edge tape edges, and edges_incomplete
MAX_EDGE_LENGTH_MM = 5_000_000
# Client-only caps per event. Each edge tape is a material lookup (and maybe
# a new placeholder) on CK OPS; the server allows 200 new materials per batch.
MAX_EDGE_TAPES_PER_EVENT = 5_000
MAX_DISTINCT_EDGE_TAPES_PER_EVENT = 200
# co_job_id is the CO job number: 1-9 ASCII digits (server _co_job_id_digits).
CO_JOB_ID_RE = re.compile(r"[0-9]{1,9}")
# Server clean_text turns these Unicode categories into spaces.
_HIDDEN_CATEGORIES = frozenset({"Cc", "Cf", "Zl", "Zp"})

# Fixed namespace so a (ref, stage) pair always gives the same event_id.
# A replay after a lost stage record is then a server-side "duplicate".
_EVENT_NAMESPACE = uuid.UUID("5f0c6f0e-3d8a-4c2b-9a51-6b1e0c7d2a40")


def compute_jmck_ref(job_path: str, jobs_root: str = JOBS_ROOT) -> Optional[str]:
    """Return the CK OPS join key for a job folder, or None.

    Rule: path relative to ``jobs_root``, a leading ``printed\\`` removed,
    ``/`` separators, lower case. Windows path rules are used on every OS.
    Returns None when the path is outside ``jobs_root``, is the root
    itself, or is the Printed folder itself.
    """
    if not isinstance(job_path, str) or not job_path.strip():
        return None
    root = ntpath.normcase(ntpath.normpath(jobs_root))
    path = ntpath.normpath(job_path.strip())
    path_cmp = ntpath.normcase(path)
    if not path_cmp.startswith(root.rstrip("\\") + "\\"):
        return None
    relative = path[len(root.rstrip("\\")) + 1:]
    parts = [p for p in relative.split("\\") if p]
    if parts and parts[0].lower() == PRINTED_SEGMENT:
        parts = parts[1:]
    if not parts:
        return None
    return "/".join(parts).lower()


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def default_event_id(jmck_ref: str, stage: str) -> str:
    """Deterministic event id for one stage of one job."""
    return str(uuid.uuid5(_EVENT_NAMESPACE, f"{jmck_ref}|{stage}"))


def build_event(
    stage: str,
    jmck_ref: str,
    job_name: str,
    *,
    co_job_id: Optional[str] = None,
    customer: Optional[str] = None,
    materials: Optional[list[dict[str, Any]]] = None,
    occurred_at: Optional[str] = None,
    event_id: Optional[str] = None,
) -> dict[str, Any]:
    """Build one ingest event dict. Raises ValueError if it is not valid.

    ``event_id`` defaults to ``default_event_id(jmck_ref, stage)``.
    ``occurred_at`` defaults to now (UTC, ISO 8601 with offset).
    The materials list is copied; the caller's list is not kept.
    """
    event = {
        "event_id": event_id if event_id is not None
        else default_event_id(jmck_ref, stage),
        "jmck_ref": jmck_ref,
        "co_job_id": co_job_id,
        "job_name": job_name,
        "customer": customer,
        "stage": stage,
        "occurred_at": occurred_at if occurred_at is not None else _now_iso(),
        "materials": None if materials is None
        else [_copy_material(m) for m in materials if not _code_too_long(m)],
    }
    errors = validate_event(event)
    if errors:
        raise ValueError("invalid CK OPS event: " + "; ".join(errors))
    return event


def _code_too_long(material: Any) -> bool:
    """True for a line whose code the server refuses; logs a warning."""
    code = material.get("code") if isinstance(material, dict) else None
    if isinstance(code, str) and len(code) > MAX_CODE_CHARS:
        logger.warning(
            "CK OPS material dropped: code is %d chars (max %d): %.60s...",
            len(code), MAX_CODE_CHARS, code,
        )
        return True
    return False


def _cut_raw_name(item: dict[str, Any]) -> dict[str, Any]:
    """Copy of ``item`` with a string ``raw_name`` cut to ``MAX_RAW_NAME_CHARS``."""
    raw_name = item.get("raw_name")
    if isinstance(raw_name, str) and len(raw_name) > MAX_RAW_NAME_CHARS:
        return {**item, "raw_name": raw_name[:MAX_RAW_NAME_CHARS]}
    return dict(item)


def _tape_length_rank(tape: Any) -> float:
    length = tape.get("length_mm") if isinstance(tape, dict) else None
    return float(length) if _is_number(length) else -1.0


def _cap_edge_tapes(tapes: list[Any]) -> list[Any]:
    """At most ``MAX_EDGE_TAPES_PER_MATERIAL`` tapes: the longest, first order kept."""
    if len(tapes) <= MAX_EDGE_TAPES_PER_MATERIAL:
        return tapes
    ranked = sorted(range(len(tapes)), key=lambda i: (-_tape_length_rank(tapes[i]), i))
    keep = set(ranked[:MAX_EDGE_TAPES_PER_MATERIAL])
    logger.warning(
        "CK OPS material has %d edge tapes; kept the %d longest",
        len(tapes), MAX_EDGE_TAPES_PER_MATERIAL,
    )
    return [tape for index, tape in enumerate(tapes) if index in keep]


def _copy_material(material: Any) -> Any:
    """Copy one material line with the server limits applied (bad input is kept for validation)."""
    if not isinstance(material, dict):
        return material
    copy = _cut_raw_name(material)
    description = copy.get("description")
    if isinstance(description, str) and len(description) > MAX_DESCRIPTION_CHARS:
        copy["description"] = description[:MAX_DESCRIPTION_CHARS]
    tapes = copy.get("edge_tapes")
    if isinstance(tapes, list):
        copied = [_cut_raw_name(t) if isinstance(t, dict) else t for t in tapes]
        copy["edge_tapes"] = _cap_edge_tapes(copied)
    return copy


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _blank_after_clean(value: str) -> bool:
    """True when the server's clean_text leaves nothing: only spaces,
    controls and zero-width or bidi format characters."""
    return all(
        ch.isspace() or unicodedata.category(ch) in _HIDDEN_CATEGORIES
        for ch in unicodedata.normalize("NFKC", value)
    )


def _in_range(value: Any, high: float) -> bool:
    """Integer from 0 to ``high``."""
    return (
        isinstance(value, int) and not isinstance(value, bool)
        and 0 <= value <= high
    )


def _validate_iso_tz(value: Any) -> Optional[str]:
    if not isinstance(value, str) or not value:
        return "occurred_at must be a non-empty string"
    text = value[:-1] + "+00:00" if value.endswith("Z") else value
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return "occurred_at is not ISO 8601"
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        return "occurred_at has no timezone"
    return None


def _validate_material(index: int, material: Any) -> list[str]:
    prefix = f"materials[{index}]"
    if not isinstance(material, dict):
        return [f"{prefix} must be an object"]
    errors: list[str] = []
    keys = set(material)
    if not MATERIAL_KEYS <= keys <= MATERIAL_KEYS | OPTIONAL_MATERIAL_KEYS:
        missing = sorted(MATERIAL_KEYS - keys)
        extra = sorted(keys - MATERIAL_KEYS - OPTIONAL_MATERIAL_KEYS)
        if missing:
            errors.append(f"{prefix} missing keys {missing}")
        if extra:
            errors.append(f"{prefix} unknown keys {extra}")
    code = material.get("code")
    if (
        not isinstance(code, str) or len(code) > MAX_CODE_CHARS
        or _blank_after_clean(code)
    ):
        errors.append(f"{prefix}.code must be a non-blank string of at most {MAX_CODE_CHARS} chars")
    description = material.get("description")
    if not isinstance(description, str) or len(description) > MAX_DESCRIPTION_CHARS:
        errors.append(f"{prefix}.description must be a string of at most {MAX_DESCRIPTION_CHARS} chars")
    sheets = material.get("sheets")
    if (
        not isinstance(sheets, int) or isinstance(sheets, bool)
        or not 1 <= sheets <= MAX_SHEETS_PER_LINE
    ):
        errors.append(f"{prefix}.sheets must be an integer from 1 to {MAX_SHEETS_PER_LINE}")
    for key in _MATERIAL_DIMENSION_KEYS:
        value = material.get(key)
        high = MAX_THICKNESS_MM if key == "thickness_mm" else MAX_SHEET_SIDE_MM
        if value is not None and (not _is_number(value) or not 0 < value <= high):
            errors.append(f"{prefix}.{key} must be a number above 0 and at most {high}, or null")
    if "raw_name" in material:
        raw_name = material["raw_name"]
        if not isinstance(raw_name, str) or not raw_name or len(raw_name) > MAX_RAW_NAME_CHARS:
            errors.append(f"{prefix}.raw_name must be a non-empty string of at most {MAX_RAW_NAME_CHARS} chars")
    if "edge_tapes" in material:
        errors.extend(_validate_edge_tapes(prefix, material["edge_tapes"]))
    if "edges_incomplete" in material:
        incomplete = material["edges_incomplete"]
        if not _in_range(incomplete, MAX_EDGES):
            errors.append(f"{prefix}.edges_incomplete must be an integer from 0 to {MAX_EDGES}")
    return errors


def split_valid_materials(materials: list[Any]) -> tuple[list[Any], list[int]]:
    """Split material lines into (lines the server accepts, dropped indexes).

    Each line gets the same limits as ``build_event`` (cut texts, capped
    tapes) and is then checked alone, so one bad line does not cost the
    whole list. The caller's lines are not changed.
    """
    valid: list[Any] = []
    dropped: list[int] = []
    for index, material in enumerate(materials):
        copy = _copy_material(material)
        if _validate_material(index, copy):
            dropped.append(index)
        else:
            valid.append(copy)
    return valid, dropped


def edge_tape_cap_reason(materials: Any) -> Optional[str]:
    """Reason text when ``materials`` hold more edge tapes, or more distinct
    tape names, than one event may send; ``None`` when inside the caps."""
    total = 0
    names: set = set()
    for material in materials or ():
        tapes = material.get("edge_tapes") if isinstance(material, dict) else None
        if not isinstance(tapes, list):
            continue
        total += len(tapes)
        names.update(t.get("raw_name") for t in tapes if isinstance(t, dict))
    if total > MAX_EDGE_TAPES_PER_EVENT:
        return f"{total} edge tapes (max {MAX_EDGE_TAPES_PER_EVENT})"
    if len(names) > MAX_DISTINCT_EDGE_TAPES_PER_EVENT:
        return (
            f"{len(names)} edge tape names "
            f"(max {MAX_DISTINCT_EDGE_TAPES_PER_EVENT})"
        )
    return None


def _validate_edge_tape(prefix: str, tape: Any) -> list[str]:
    if not isinstance(tape, dict):
        return [f"{prefix} must be an object"]
    errors: list[str] = []
    if set(tape) != EDGE_TAPE_KEYS:
        errors.append(f"{prefix} must have keys {sorted(EDGE_TAPE_KEYS)}")
    raw_name = tape.get("raw_name")
    if (
        not isinstance(raw_name, str) or len(raw_name) > MAX_RAW_NAME_CHARS
        or _blank_after_clean(raw_name)
    ):
        errors.append(f"{prefix}.raw_name must be a non-blank string of at most {MAX_RAW_NAME_CHARS} chars")
    if not _in_range(tape.get("edges"), MAX_EDGES):
        errors.append(f"{prefix}.edges must be an integer from 0 to {MAX_EDGES}")
    length = tape.get("length_mm")
    if length is not None and (
        not _is_number(length) or not 0 < length <= MAX_EDGE_LENGTH_MM
    ):
        errors.append(f"{prefix}.length_mm must be a number above 0 and at most {MAX_EDGE_LENGTH_MM}, or null")
    return errors


def _validate_edge_tapes(prefix: str, tapes: Any) -> list[str]:
    if not isinstance(tapes, list):
        return [f"{prefix}.edge_tapes must be a list"]
    errors: list[str] = []
    if len(tapes) > MAX_EDGE_TAPES_PER_MATERIAL:
        errors.append(f"{prefix}.edge_tapes must have at most {MAX_EDGE_TAPES_PER_MATERIAL} items")
    for index, tape in enumerate(tapes):
        errors.extend(_validate_edge_tape(f"{prefix}.edge_tapes[{index}]", tape))
    return errors


def _validate_materials(stage: Any, materials: Any) -> list[str]:
    if materials is None:
        return []
    if stage != STAGE_FILES_READY:
        return ["materials must be null unless stage is files_ready"]
    if not isinstance(materials, list):
        return ["materials must be a list or null"]
    errors: list[str] = []
    if len(materials) > MAX_MATERIALS_PER_EVENT:
        errors.append(f"materials must have at most {MAX_MATERIALS_PER_EVENT} items")
    for index, material in enumerate(materials):
        errors.extend(_validate_material(index, material))
    return errors


def _validate_optional_str(event: dict[str, Any], key: str) -> list[str]:
    value = event.get(key)
    if value is not None and (not isinstance(value, str) or not value):
        return [f"{key} must be a non-empty string or null"]
    return []


def validate_event(event: Any) -> tuple[str, ...]:
    """Check one event against the ingest contract.

    Returns a tuple of error strings; an empty tuple means valid.
    Never raises. Error strings never contain event values.
    """
    if not isinstance(event, dict):
        return ("event must be an object",)
    errors: list[str] = []
    keys = set(event)
    if keys != EVENT_KEYS:
        missing = sorted(EVENT_KEYS - keys)
        extra = sorted(keys - EVENT_KEYS)
        if missing:
            errors.append(f"missing keys {missing}")
        if extra:
            errors.append(f"unknown keys {extra}")
    event_id = event.get("event_id")
    if not isinstance(event_id, str) or not event_id:
        errors.append("event_id must be a non-empty string")
    ref = event.get("jmck_ref")
    if (
        not isinstance(ref, str) or not ref or ref != ref.lower()
        or "\\" in ref or ref.startswith("/") or ref.endswith("/")
    ):
        errors.append("jmck_ref must be a lower-case relative '/' path")
    job_name = event.get("job_name")
    if not isinstance(job_name, str) or not job_name:
        errors.append("job_name must be a non-empty string")
    co_job_id = event.get("co_job_id")
    if co_job_id is not None and (
        not isinstance(co_job_id, str) or not CO_JOB_ID_RE.fullmatch(co_job_id)
    ):
        errors.append("co_job_id must be 1-9 digits or null")
    errors.extend(_validate_optional_str(event, "customer"))
    stage = event.get("stage")
    if stage not in STAGES:
        errors.append(f"stage must be one of {list(STAGES)}")
    tz_error = _validate_iso_tz(event.get("occurred_at"))
    if tz_error:
        errors.append(tz_error)
    errors.extend(_validate_materials(stage, event.get("materials")))
    return tuple(errors)
