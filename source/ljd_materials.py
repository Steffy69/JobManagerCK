"""CabMaster ``.ljd`` / ``_pics.xml`` reader and per-job material summary.

CabMaster (Custom Design) jobs write one ``.ljd`` label file per sheet. It is
XML: a ``<LabelDesign>`` block, a ``<Plate>`` (``Width W`` = sheet length,
``Height H`` = sheet width) and one ``<LabelData>`` per part. Each part has
``<DataField>`` items with ``<Name>`` and ``<Value>`` (text either inside
``<Text>`` or direct). The fields used here: ``Material``, ``Thickness``,
``Width``, ``Length``, ``Quantity``, ``SheetName`` (``<material>_NNN``, plus
``_Flip`` / ``_NotNested`` for the back side of the same sheet),
``Edging Code`` (``2L2S``), ``Label Edge Material [Top|Bottom|Left|Right|Front]``
and the side flags ``Label Edge Top|Bot|Left|Right``. Image fields are
base64 CDATA blocks and are ignored.

The job also has ``<job>_pics.xml`` with one ``<SheetName>`` and ``<Plate>``
per ``.nc`` file (Flip files included). It is the fallback when no ``.ljd``
can be read.

Each file is read with one ``read()`` (SMB shares are slow with many small
reads) and fed to ``XMLPullParser`` in ``FEED_CHUNK_BYTES`` slices; finished
elements are cleared as they stream. A file larger than
``MAX_LABEL_FILE_BYTES`` is refused. XML safety comes from expat: external
entities are never loaded (an unknown entity is a parse error) and the
expat amplification limit refuses entity bombs. Any error in one file makes
that file a failed file (``LjdParseError``). Nothing in the job folder is
executed. This module does file I/O: call it from a worker thread.

Trust rule (review fix, 2026-12-13): ``summarise_ljd_job`` returns ``None``
when any ``.ljd`` file fails, or when the distinct-sheet count of a
material set (file name without ``_NNNN``) does not match its ``.nc``
sheet files. The caller then uses the next source (``_pics.xml``, then the
``.nc`` files), so a job is never sent with too few sheets.

Write race (fix, 2026-12-13): files_ready is sent once per job, so the
caller first waits for stable label files (``find_stable_label_files``:
names, sizes and mtimes unchanged over ``STABLE_INTERVAL_S``, at most
``STABLE_MAX_WAIT_S``). A file whose size changes during the read is a
failed file, and one failed ``_pics.xml`` drops the whole ``_pics.xml``
result, like the ``.ljd`` trust rule. The ``_pics.xml`` result must also
pass the same per-material-set sheet count check (``<set>_pics.xml`` vs
``<set>_NNNN.nc``), so a missing ``_pics.xml`` sends the job to the ``.nc``.

``edges_incomplete`` (optional int on a material line): number of pieces
(label quantity applied) with at least one edge whose tape name is a
CabMaster error value such as ``#ERR!``. Those edges are missing from
``edge_tapes``.
"""

from __future__ import annotations

import logging
import math
import os
import re
import time
import xml.etree.ElementTree as ET
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any, Dict, Iterable, List, Optional, Sequence, Set, Tuple

from material_resolver import normalise_material, resolve_material

logger = logging.getLogger(__name__)

LJD_SUFFIX = ".ljd"
PICS_SUFFIX = "_pics.xml"
# Real .ljd files are 0.4-0.8 MB (images); anything this big is not a label file.
MAX_LABEL_FILE_BYTES = 8 * 1024 * 1024
# The file is in memory after one read; feed the parser in slices so it can
# clear finished elements and memory stays near one file. Small slices also
# bound how many elements one feed builds before the limits below are checked.
FEED_CHUNK_BYTES = 64 * 1024
# Real files nest 6 deep and hold about 60 elements per label. Elements stay
# in memory until their root child ends, so a crafted file could otherwise
# cost about 100 bytes of RAM per file byte.
MAX_XML_DEPTH = 16
MAX_ELEMENTS_PER_CHILD = 10_000

SIDES: Tuple[str, ...] = ("Top", "Bottom", "Left", "Right", "Front")
# Side -> its "Label Edge <flag>" field. Front has no flag field.
_SIDE_FLAGS = {"Top": "Top", "Bottom": "Bot", "Left": "Left", "Right": "Right"}

_EXTRA_SIDE_RE = re.compile(r"(?:_(?:flip|notnested))+$", re.IGNORECASE)
_SHEET_NUMBER_RE = re.compile(r"_\d+$")
_FILE_SUFFIX_RE = re.compile(r"\.[^.]*$")
_THICKNESS_IN_NAME_RE = re.compile(r"(\d+(?:\.\d+)?)\s*mm", re.IGNORECASE)
_EDGING_CODE_RE = re.compile(r"^(?:(\d)L)?(?:(\d)S)?$", re.IGNORECASE)
# CabMaster writes spreadsheet-style errors ("#ERR!") into some edge fields.
_ERROR_VALUE_RE = re.compile(r"^#.*[!?]$")
EDGE_LENGTH_DECIMALS = 1
# Label files are stable when nothing changed over one interval (write race).
STABLE_INTERVAL_S = 1.0
# Longest wait for stable label files; the files are then read anyway.
STABLE_MAX_WAIT_S = 5.0


class LjdParseError(Exception):
    """A label file cannot be read or is not CabMaster label XML. Names the file."""

    def __init__(self, message: str, source: str) -> None:
        super().__init__(f"{message} (source: {source})")
        self.source = source


@dataclass(frozen=True)
class LjdPart:
    sheet_name: str
    material: str
    thickness: Optional[float]
    width: Optional[float]
    length: Optional[float]
    quantity: int
    quantity_raw: str
    edging_code: str
    edges: Tuple[Tuple[str, str], ...]  # (side, edge tape raw name)
    error_edges: Tuple[Tuple[str, str], ...] = ()  # (side, "#ERR!"-style value), not used


@dataclass(frozen=True)
class LjdSheetFile:
    path: str
    plate_length: Optional[float]
    plate_width: Optional[float]
    parts: Tuple[LjdPart, ...]


@dataclass(frozen=True)
class PicsSheet:
    sheet_name: str
    plate_length: Optional[float]
    plate_width: Optional[float]


# -- names ------------------------------------------------------------------


def strip_extra_side(name: str) -> str:
    """Remove trailing ``_Flip`` / ``_NotNested`` (any case) and spaces."""
    return _EXTRA_SIDE_RE.sub("", (name or "").strip()).strip()


def material_from_sheet_name(sheet_name: str) -> str:
    """``"16mm Warm Oak_001_Flip"`` -> ``"16mm Warm Oak"``."""
    return _SHEET_NUMBER_RE.sub("", strip_extra_side(sheet_name)).strip()


def sheet_key(sheet_name: str) -> str:
    """Identity of a physical sheet: the Flip side is the same sheet."""
    return normalise_material(strip_extra_side(sheet_name))


def material_set(path: str) -> str:
    """Material set of a job file: ``.../Job_Oak_0002_Flip.nc`` -> ``"job_oak"``."""
    stem = _FILE_SUFFIX_RE.sub("", os.path.basename(path))
    return _SHEET_NUMBER_RE.sub("", strip_extra_side(stem)).strip().lower()


def is_extra_side_path(path: str) -> bool:
    """True for a ``_Flip`` / ``_NotNested`` file (other side of a sheet)."""
    stem = _FILE_SUFFIX_RE.sub("", os.path.basename(path))
    return strip_extra_side(stem) != stem.strip()


def thickness_from_name(name: str) -> Optional[float]:
    match = _THICKNESS_IN_NAME_RE.search(name or "")
    return float(match.group(1)) if match else None


# -- XML helpers -------------------------------------------------------------


def _to_float(raw: Optional[str]) -> Optional[float]:
    try:
        value = float((raw or "").strip())
    except ValueError:
        return None
    return value if math.isfinite(value) and value > 0 else None


def _field_value(field: ET.Element) -> str:
    value = field.find("Value")
    if value is None:
        return ""
    text_child = value.find("Text")
    text = text_child.text if text_child is not None else value.text
    return (text or "").strip()


def _label_fields(label: ET.Element) -> Dict[str, str]:
    fields: Dict[str, str] = {}
    for field in label.findall("DataField"):
        name = field.findtext("Name")
        if name and field.findtext("Type") != "Image":
            fields.setdefault(name.strip(), _field_value(field))
    return fields


def _plate_dims(plate: ET.Element) -> Tuple[Optional[float], Optional[float]]:
    width = plate.find("Width")
    height = plate.find("Height")
    length_mm = _to_float(width.get("W")) if width is not None else None
    width_mm = _to_float(height.get("H")) if height is not None else None
    return length_mm, width_mm


def _read_capped(path: str) -> bytes:
    """Whole file in one ``read()``; refuses files over ``MAX_LABEL_FILE_BYTES``."""
    try:
        with open(path, "rb") as handle:
            size = os.fstat(handle.fileno()).st_size
            if size > MAX_LABEL_FILE_BYTES:
                raise LjdParseError(f"File too large ({size} bytes)", path)
            data = handle.read(MAX_LABEL_FILE_BYTES + 1)
    except OSError as exc:
        raise LjdParseError(f"Cannot open file: {exc}", path) from exc
    if len(data) > MAX_LABEL_FILE_BYTES:
        raise LjdParseError(f"File too large (over {MAX_LABEL_FILE_BYTES} bytes)", path)
    if len(data) != size:
        raise LjdParseError(f"File changed while reading ({size} -> {len(data)} bytes)", path)
    return data


def _feed_slices(data: bytes):
    """``FEED_CHUNK_BYTES`` slices of ``data``, then ``None`` (= close the parser)."""
    view = memoryview(data)
    for offset in range(0, len(data), FEED_CHUNK_BYTES):
        yield view[offset:offset + FEED_CHUNK_BYTES]
    yield None


def _iter_elements(path: str, root_tag: str, tags: Sequence[str]):
    """Stream ``(tag, element)`` for direct children of the root with a wanted tag.

    The file is read once, then parsed with ``XMLPullParser``. Every finished
    root child is dropped from the tree, so memory stays near one file. Any
    error is raised as ``LjdParseError`` naming the file.
    """
    data = _read_capped(path)
    parser = ET.XMLPullParser(events=("start", "end"))
    depth = 0
    child_elements = 0
    root = None
    try:
        for piece in _feed_slices(data):
            if piece is None:
                parser.close()
            else:
                parser.feed(piece)
            for event, elem in parser.read_events():
                if event == "start":
                    if root is None:
                        root = elem
                        if elem.tag != root_tag:
                            raise LjdParseError(f"Root element is <{elem.tag}>, expected <{root_tag}>", path)
                    depth += 1
                    child_elements += 1
                    if depth > MAX_XML_DEPTH:
                        raise LjdParseError(f"XML is nested too deep (over {MAX_XML_DEPTH} levels)", path)
                    if child_elements > MAX_ELEMENTS_PER_CHILD:
                        raise LjdParseError(
                            f"XML has too many elements in one block (over {MAX_ELEMENTS_PER_CHILD})", path)
                    continue
                depth -= 1
                if depth == 1:
                    if elem.tag in tags:
                        yield elem.tag, elem
                    root.clear()
                    child_elements = 0
    except LjdParseError:
        raise
    except ET.ParseError as exc:
        raise LjdParseError(f"Not valid XML: {exc}", path) from exc
    except Exception as exc:  # noqa: BLE001 - e.g. LookupError for a bogus encoding=
        raise LjdParseError(f"Cannot parse file ({type(exc).__name__}: {exc})", path) from exc


@contextmanager
def _as_parse_error(path: str):
    """Turn any error while reading one file into ``LjdParseError`` naming it."""
    try:
        yield
    except LjdParseError:
        raise
    except Exception as exc:  # noqa: BLE001 - one bad file must never null the job
        raise LjdParseError(f"Cannot read file ({type(exc).__name__}: {exc})", path) from exc


# -- .ljd --------------------------------------------------------------------


def _part_edges(fields: Dict[str, str]) -> Tuple[Tuple[Tuple[str, str], ...], Tuple[Tuple[str, str], ...]]:
    """``(edges, error_edges)``: filled sides, and sides holding an error value."""
    general = fields.get("Label Edge Material", "")
    edges = []
    errors = []
    for side in SIDES:
        tape = fields.get(f"Label Edge Material {side}", "")
        flag = _SIDE_FLAGS.get(side)
        if not tape and flag and fields.get(f"Label Edge {flag}", ""):
            tape = general
        if not tape:
            continue
        if _ERROR_VALUE_RE.match(tape):
            errors.append((side, tape))
        else:
            edges.append((side, tape))
    return tuple(edges), tuple(errors)


def _part_quantity(raw: str) -> int:
    try:
        value = int(float(raw))
    except ValueError:
        return 1
    return value if value >= 1 else 1


def _parse_part(fields: Dict[str, str]) -> LjdPart:
    quantity_raw = fields.get("Quantity", "")
    edges, error_edges = _part_edges(fields)
    return LjdPart(
        sheet_name=fields.get("SheetName", ""),
        material=fields.get("Material", ""),
        thickness=_to_float(fields.get("Thickness")),
        width=_to_float(fields.get("Width")),
        length=_to_float(fields.get("Length")),
        quantity=_part_quantity(quantity_raw),
        quantity_raw=quantity_raw,
        edging_code=fields.get("Edging Code", ""),
        edges=edges,
        error_edges=error_edges,
    )


def parse_ljd_file(path: str) -> LjdSheetFile:
    """Parse one CabMaster ``.ljd`` label file. Raises ``LjdParseError`` only."""
    plate: Tuple[Optional[float], Optional[float]] = (None, None)
    parts: List[LjdPart] = []
    with _as_parse_error(path):
        for tag, elem in _iter_elements(path, "LabelJobData", ("Plate", "LabelData")):
            if tag == "Plate":
                plate = _plate_dims(elem)
            else:
                parts.append(_parse_part(_label_fields(elem)))
    return LjdSheetFile(path=path, plate_length=plate[0], plate_width=plate[1], parts=tuple(parts))


def parse_pics_file(path: str) -> Tuple[PicsSheet, ...]:
    """Parse ``<job>_pics.xml``: one entry per ``.nc`` file. Raises ``LjdParseError`` only."""
    sheets: List[PicsSheet] = []
    with _as_parse_error(path):
        for _tag, elem in _iter_elements(path, "Thumbnails", ("DataField",)):
            props = elem.find("Properties")
            if props is None:
                continue
            plate = props.find("Plate")
            length_mm, width_mm = _plate_dims(plate) if plate is not None else (None, None)
            sheets.append(PicsSheet((props.findtext("SheetName") or "").strip(), length_mm, width_mm))
    return tuple(sheets)


# -- edge tape totals ----------------------------------------------------------


def _edge_length(part: LjdPart, sides: Sequence[str], single_tape: bool) -> Optional[float]:
    """Edge length of ``sides`` for one piece, or None if it cannot be known.

    Top/Bottom run along one part dimension and Left/Right along the other,
    so equal counts give ``n * (L + W)``. Otherwise the ``Edging Code``
    (``<n>L<n>S``) gives long / short counts when one tape covers the part.
    """
    if part.length is None or part.width is None or "Front" in sides:
        return None
    top_bottom = sum(1 for s in sides if s in ("Top", "Bottom"))
    left_right = sum(1 for s in sides if s in ("Left", "Right"))
    if top_bottom == left_right:
        return top_bottom * (part.length + part.width)
    match = _EDGING_CODE_RE.match(part.edging_code.strip()) if single_tape else None
    if not match or not part.edging_code.strip():
        return None
    longs, shorts = int(match.group(1) or 0), int(match.group(2) or 0)
    if longs + shorts != len(sides):
        return None
    return longs * max(part.length, part.width) + shorts * min(part.length, part.width)


def _part_tapes(part: LjdPart) -> List[Tuple[str, int, Optional[float]]]:
    """``(tape, edges, length_mm or None)`` per tape on one part, quantity applied."""
    by_tape: Dict[str, List[str]] = {}
    for side, tape in part.edges:
        by_tape.setdefault(tape, []).append(side)
    single = len(by_tape) == 1
    result = []
    for tape, sides in by_tape.items():
        length = _edge_length(part, sides, single)
        total = None if length is None else length * part.quantity
        result.append((tape, len(sides) * part.quantity, total))
    return result


def _add_tapes(tapes: Dict[str, Dict[str, Any]], part: LjdPart) -> Dict[str, Dict[str, Any]]:
    """Return a new tape map with ``part``'s edges added."""
    merged = dict(tapes)
    for tape, edges, length in _part_tapes(part):
        old = merged.get(tape)
        if old is None:
            merged[tape] = {"raw_name": tape, "edges": edges, "length_mm": length}
            continue
        total = None if old["length_mm"] is None or length is None else old["length_mm"] + length
        merged[tape] = {"raw_name": tape, "edges": old["edges"] + edges, "length_mm": total}
    return merged


# -- job summary ---------------------------------------------------------------


@dataclass(frozen=True)
class _Group:
    raw_name: str
    thickness: Optional[float]
    length: Optional[float]
    width: Optional[float]
    sheets: Tuple[str, ...]
    tapes: Tuple[Tuple[str, Dict[str, Any]], ...]
    incomplete: int = 0  # pieces with an error edge value ("#ERR!")


def _rounded_tape(tape: Dict[str, Any]) -> Dict[str, Any]:
    length = tape["length_mm"]
    return {**tape, "length_mm": None if length is None else round(length, EDGE_LENGTH_DECIMALS)}


def _material_row(group: _Group) -> Dict[str, Any]:
    row: Dict[str, Any] = {
        "code": resolve_material(group.raw_name)["code"],
        "description": group.raw_name,
        "raw_name": group.raw_name,
        "sheets": len(group.sheets),
        "thickness_mm": group.thickness,
        "width_mm": group.width,
        "length_mm": group.length,
    }
    if group.tapes:
        row["edge_tapes"] = [_rounded_tape(tape) for _name, tape in group.tapes]
    if group.incomplete:
        row["edges_incomplete"] = group.incomplete
    return row


def _add_sheet(groups: Dict[Tuple[Any, ...], _Group], raw_name: str, thickness: Optional[float],
               length: Optional[float], width: Optional[float], sheet: str,
               part: Optional[LjdPart] = None) -> None:
    key = (normalise_material(raw_name), thickness, length, width)
    group = groups.get(key) or _Group(raw_name, thickness, length, width, (), ())
    sheets = group.sheets if sheet in group.sheets else group.sheets + (sheet,)
    tapes = group.tapes
    incomplete = group.incomplete
    if part is not None and part.edges:
        tapes = tuple(_add_tapes(dict(group.tapes), part).items())
    if part is not None and part.error_edges:
        incomplete += part.quantity
    groups[key] = _Group(group.raw_name, thickness, length, width, sheets, tapes, incomplete)


def _resolve_part_material(part: LjdPart) -> Tuple[str, Optional[float]]:
    material = strip_extra_side(part.material) or material_from_sheet_name(part.sheet_name)
    thickness = part.thickness if part.thickness is not None else thickness_from_name(material)
    return material, thickness


def _add_file_parts(groups: Dict[Tuple[Any, ...], _Group], sheet_file: LjdSheetFile,
                    warnings: List[str]) -> Set[str]:
    """Add one parsed ``.ljd`` file to ``groups``; return the sheet keys it used."""
    name = os.path.basename(sheet_file.path)
    used: Set[str] = set()
    for part in sheet_file.parts:
        material, thickness = _resolve_part_material(part)
        if not material:
            warnings.append(f"{name}: part has no Material and no SheetName; skipped.")
            continue
        for side, value in part.error_edges:
            warnings.append(f'{name}: edge {side} has error value "{value}"; not counted.')
        if part.quantity_raw and str(part.quantity) != part.quantity_raw.strip():
            warnings.append(f'{name}: Quantity "{part.quantity_raw}" is not a whole number; used {part.quantity}.')
        sheet = sheet_key(part.sheet_name) if part.sheet_name else f"FILE:{sheet_file.path.lower()}"
        used.add(sheet)
        _add_sheet(groups, material, thickness, sheet_file.plate_length, sheet_file.plate_width, sheet, part)
    return used


def _sheet_count_mismatch(ljd_sheets: Dict[str, Set[str]], nc_paths: Iterable[str],
                          source: str = ".ljd") -> Optional[str]:
    """Reason text if a material set has a different sheet count in ``source`` and .nc."""
    nc_counts: Dict[str, int] = {}
    for path in {os.path.basename(p).lower(): p for p in nc_paths}.values():
        if not is_extra_side_path(path):
            nc_counts[material_set(path)] = nc_counts.get(material_set(path), 0) + 1
    problems = [
        f"{name}: {len(ljd_sheets.get(name, ()))} {source} sheets, {nc_counts.get(name, 0)} .nc sheets"
        for name in sorted(set(ljd_sheets) | set(nc_counts))
        if len(ljd_sheets.get(name, ())) != nc_counts.get(name, 0)
    ]
    return "sheet count does not match the .nc files (" + "; ".join(problems) + ")" if problems else None


def _not_used(warnings: List[str], reason: str) -> Tuple[None, List[str]]:
    logger.warning(".ljd materials not used, trying the next source: %s", reason)
    return None, warnings + [f".ljd materials not used: {reason}"]


def summarise_ljd_job(
    ljd_paths: Iterable[str], nc_paths: Optional[Iterable[str]] = None,
) -> Tuple[Optional[List[Dict[str, Any]]], List[str]]:
    """Build the ``materials[]`` list from a job's ``.ljd`` files.

    - Group by (normalised material, thickness, plate length, plate width),
      first-seen order.
    - Sheets = distinct ``SheetName`` per group, ``_Flip`` / ``_NotNested``
      removed (a part with no ``SheetName`` counts its file as the sheet).
    - ``edge_tapes`` only when edge fields are filled; ``edges_incomplete``
      only when some pieces have an error edge value.
    - Any file that cannot be parsed: ``None`` (the job uses the next source).
    - ``nc_paths`` given: per material set (file name without ``_NNNN``), the
      distinct ``.ljd`` sheets must equal the non-Flip, non-NotNested ``.nc``
      files, else ``None``.

    Returns ``(materials or None, warnings)``.
    """
    warnings: List[str] = []
    groups: Dict[Tuple[Any, ...], _Group] = {}
    sheets_per_set: Dict[str, Set[str]] = {}
    for path in ljd_paths:
        try:
            sheet_file = parse_ljd_file(path)
        except Exception as exc:  # noqa: BLE001 - parse_ljd_file raises LjdParseError; belt and braces
            return _not_used(warnings, f"unreadable .ljd file: {exc}")
        used = _add_file_parts(groups, sheet_file, warnings)
        sheets_per_set.setdefault(material_set(path), set()).update(used)
    if not groups:
        return None, warnings
    if nc_paths is not None:
        mismatch = _sheet_count_mismatch(sheets_per_set, nc_paths)
        if mismatch:
            return _not_used(warnings, mismatch)
    return [_material_row(g) for g in groups.values()], warnings


def summarise_pics_job(
    pics_paths: Iterable[str], nc_paths: Optional[Iterable[str]] = None,
) -> Tuple[Optional[List[Dict[str, Any]]], List[str]]:
    """Fallback: materials from ``_pics.xml`` sheet names (no edge data).

    ``nc_paths`` given: per material set, the distinct named sheets in
    ``<set>_pics.xml`` must equal the non-Flip, non-NotNested ``.nc`` files,
    else ``None`` (a missing ``_pics.xml`` is a mismatch).
    """
    warnings: List[str] = []
    groups: Dict[Tuple[Any, ...], _Group] = {}
    sheets_per_set: Dict[str, Set[str]] = {}
    for path in pics_paths:
        try:
            sheets = parse_pics_file(path)
        except Exception as exc:  # noqa: BLE001 - parse_pics_file raises LjdParseError; belt and braces
            # The other files alone would send too few sheets.
            logger.warning("_pics.xml materials not used, unreadable file: %s", exc)
            return None, warnings + [str(exc)]
        for sheet in sheets:
            material = material_from_sheet_name(sheet.sheet_name)
            if not material:
                continue
            thickness = thickness_from_name(material)
            _add_sheet(groups, material, thickness, sheet.plate_length, sheet.plate_width,
                       sheet_key(sheet.sheet_name))
            pics_set = os.path.basename(path)[: -len(PICS_SUFFIX)].strip().lower()
            sheets_per_set.setdefault(pics_set, set()).add(sheet_key(sheet.sheet_name))
    if not groups:
        return None, warnings
    if nc_paths is not None:
        mismatch = _sheet_count_mismatch(sheets_per_set, nc_paths, PICS_SUFFIX)
        if mismatch:
            logger.warning("_pics.xml materials not used, trying the next source: %s", mismatch)
            return None, warnings + [f"_pics.xml materials not used: {mismatch}"]
    return [_material_row(g) for g in groups.values()], warnings


def find_label_files(nc_paths: Iterable[str]) -> Tuple[Tuple[str, ...], Tuple[str, ...]]:
    """``(ljd paths, pics paths)`` in the folders of ``nc_paths``, sorted by name.

    Only the folders themselves are listed (no recursion). A folder that
    cannot be listed is skipped.
    """
    folders: List[str] = []
    for path in nc_paths:
        folder = os.path.dirname(os.path.abspath(path))
        if folder not in folders:
            folders.append(folder)
    ljd: List[str] = []
    pics: List[str] = []
    for folder in folders:
        try:
            entries = sorted(os.scandir(folder), key=lambda e: e.name.lower())
        except OSError:
            continue
        for entry in entries:
            lower = entry.name.lower()
            if not entry.is_file():
                continue
            if lower.endswith(LJD_SUFFIX):
                ljd.append(entry.path)
            elif lower.endswith(PICS_SUFFIX):
                pics.append(entry.path)
    return tuple(ljd), tuple(pics)


def _label_files_state(nc_paths: Sequence[str]) -> Tuple[Tuple[str, ...], Tuple[str, ...], Tuple[Any, ...]]:
    """``(ljd, pics, (path, size, mtime_ns) per file)``; a file gone has ``None`` values."""
    ljd, pics = find_label_files(nc_paths)
    stats = []
    for path in ljd + pics:
        try:
            st = os.stat(path)
            stats.append((path, st.st_size, st.st_mtime_ns))
        except OSError:
            stats.append((path, None, None))
    return ljd, pics, tuple(stats)


def find_stable_label_files(
    nc_paths: Iterable[str], *, interval: Optional[float] = None, max_wait: Optional[float] = None,
    sleep=time.sleep, clock=time.monotonic,
) -> Tuple[Tuple[str, ...], Tuple[str, ...], bool]:
    """``find_label_files`` after the label files stop changing: ``(ljd, pics, stable)``.

    Stable = the same names, sizes and mtimes before and after one
    ``interval``. Stops after ``max_wait`` with ``stable=False``. No label
    files: no wait. Blocks the calling (worker) thread.
    """
    nc_paths = list(nc_paths)
    interval = STABLE_INTERVAL_S if interval is None else interval
    max_wait = STABLE_MAX_WAIT_S if max_wait is None else max_wait
    deadline = clock() + max_wait
    state = _label_files_state(nc_paths)
    if not state[2]:
        return state[0], state[1], True
    while clock() + interval <= deadline:
        sleep(interval)
        new_state = _label_files_state(nc_paths)
        if new_state == state:
            return state[0], state[1], True
        state = new_state
    return state[0], state[1], False
