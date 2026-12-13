"""CadCode ``.nc`` header parser and per-job material summary.

``parse_nc_header_text`` / ``parse_nc_file`` are a 1:1 port of the CK OPS
``frontend/electron/cadcode/nc-parser.js`` (same regexes, same 4096-byte
read, same errors and warnings, same PANEL SIZE thickness fallback).

Real header (CadCode, Cabinetry Online jobs)::

    %
    O0851 (PATTERN 1 1210 X 2410 X 16.5 SHOPMATERIALS AVAILABLE HMRPB 16.5 WHITE CARCASE)
    (CADCODE 24.8.5: 2026-05-25 18:11:47)
    (PANEL SIZE X2410 Y1210 Z16.5)

Custom Design (CabMaster) files use a different header with no PATTERN or
CADCODE line, e.g. ``O1000 ( 2416.0 x 1219.0 x 18.0 SVETKIT_GLASS_0001.NC )``.
They raise ``NcParseError``. ``summarise_job_materials`` then uses a
file-name fallback: sheet length / width / thickness from the CabMaster
header (``parse_cabmaster_dims``) and the material code from a CadCode-style
file name (``FILENAME_RE``, e.g. ``tim_WMLC_BostnOakWM_01.nc``), resolved
with ``material_resolver.resolve_code``. A file with no dims or no code in
its name is skipped with a warning; if every file is skipped the job gets
``None`` (decision D4: send ``materials: null``).

Source order (materials catalog Build A, 2026-12-13): CabMaster ``.ljd``
label files in the job folder first (``ljd_materials``), then the job's
``_pics.xml``, then the ``.nc`` headers above. The ``.ljd`` result is used
only if every ``.ljd`` parses and its sheet count per material set matches
the ``.nc`` sheet files; else the next source is used (reason logged). ``_Flip`` / ``_NotNested``
``.nc`` files are the other side of a sheet and never add a sheet. Every
material line carries ``raw_name``: the ``.ljd`` ``Material`` text, the
CadCode header description, or the code token of the file name.

This module does file I/O. Call it from a worker thread, never the GUI thread.
"""

from __future__ import annotations

import logging
import math
import os
import re
from dataclasses import dataclass
from typing import Any, Dict, Iterable, List, Optional, Tuple

from ljd_materials import find_stable_label_files, summarise_ljd_job, summarise_pics_job
from material_resolver import normalise_material, resolve_code, resolve_material

logger = logging.getLogger(__name__)

KNOWN_CADCODE_VERSION = "24.8.5"
HEADER_READ_BYTES = 4096

PROGRAM_LINE_RE = re.compile(
    r"^O(\d+)\s*\(\s*PATTERN\s+(\d+)\s+([\d.]+)\s*X\s*([\d.]+)\s+(?:X\s*([\d.]+)\s+)?(.+)\)\s*$",
    re.IGNORECASE | re.ASCII,
)
VERSION_LINE_RE = re.compile(r"^\(\s*CADCODE\s+([\w.]+)\s*:\s*(.+?)\s*\)\s*$", re.IGNORECASE | re.ASCII)
PANEL_SIZE_LINE_RE = re.compile(
    r"^\(\s*PANEL SIZE\s+X([\d.]+)\s+Y([\d.]+)\s+Z([\d.]+)\s*\)\s*$", re.IGNORECASE | re.ASCII
)
# Custom Design (CabMaster): ``O1000 ( 2416.0 x 1219.0 x 18.0 NAME.NC )`` = L x W x T.
CABMASTER_HEADER_RE = re.compile(
    r"^O(\d+)\s*\(\s*([\d.]+)\s*x\s*([\d.]+)\s*x\s*([\d.]+)\s+\S+\s*\)",
    re.IGNORECASE | re.ASCII,
)
# ``<job>_<label>_<code>_<sheet>.nc``; greedy prefix allows extra underscores.
FILENAME_RE = re.compile(
    # Prefix needs >=1 char, so both CadCode-style "<cust>_<job>_<code>_<sheet>.nc"
    # and real CabMaster "<job>_<decor>_<NNNN>.nc" (e.g. AnitaRobes_CoastalO_0001.nc)
    # match. A short decor name that is not a canonical code goes to the backend
    # as an unmapped material for Aleks to map once (Stefan, 2026-12-12).
    r"^(?P<prefix>.+)_(?P<code>[A-Za-z0-9]*[A-Za-z][A-Za-z0-9]*)_(?P<sheet>\d+)\.nc$",
    re.IGNORECASE,
)
# ``<name>_Flip.nc`` / ``<name>_NotNested.nc``: other side of a sheet, not a sheet.
EXTRA_SIDE_NC_RE = re.compile(r".+_(?:flip|notnested)\.nc$", re.IGNORECASE)
_LINE_SPLIT_RE = re.compile(r"\r\n|\r|\n")
# JS ``String.trim()`` also strips U+FEFF (a UTF-8 BOM); ``str.strip()`` does not.
_BOM = "\ufeff"
_JS_FLOAT_RE = re.compile(r"\d+(?:\.\d*)?|\.\d+", re.ASCII)


class NcParseError(Exception):
    """A ``.nc`` header does not match the CadCode format. Names the source."""

    def __init__(self, message: str, source: str) -> None:
        super().__init__(f"{message} (source: {source})")
        self.source = source


@dataclass(frozen=True)
class NcHeader:
    program_number: str
    sheet_number: int
    sheet_width: float
    sheet_length: float
    thickness: float
    nominal_thickness: int
    material_raw: str
    cadcode_version: str
    cadcode_version_expected: bool
    generated_at: str
    pix_prefix: str
    warnings: Tuple[str, ...]


def _parse_float(raw: str) -> float:
    """JS ``Number.parseFloat`` for the ``[\\d.]+`` strings the regexes capture."""
    match = _JS_FLOAT_RE.match(raw)
    return float(match.group(0)) if match else math.nan


def _js_num(value: float) -> str:
    """Format a number the way a JS template literal does (1210, not 1210.0)."""
    if math.isfinite(value) and value == int(value):
        return str(int(value))
    return str(value)


def _js_trim(line: str) -> str:
    """Trim like JS ``String.trim()`` for header lines (whitespace and BOM)."""
    trimmed = line.strip()
    while trimmed.startswith(_BOM) or trimmed.endswith(_BOM):
        trimmed = trimmed.strip(_BOM).strip()
    return trimmed


def _to_content_lines(text: str) -> List[str]:
    lines = (_js_trim(line) for line in _LINE_SPLIT_RE.split(text))
    return [line for line in lines if line and line != "%"]


def _resolve_thickness(
    inline_raw: Optional[str],
    panel_match: Optional[re.Match],
    sheet_width: float,
    sheet_length: float,
    source: str,
) -> Tuple[float, List[str]]:
    warnings: List[str] = []
    if inline_raw is not None:
        thickness = _parse_float(inline_raw)
        if panel_match:
            panel_x, panel_y = panel_match.group(1), panel_match.group(2)
            # PANEL SIZE restates the sheet with X/Y swapped: X = length, Y = width.
            if not (_parse_float(panel_x) == sheet_length and _parse_float(panel_y) == sheet_width):
                warnings.append(
                    f"PANEL SIZE line (X{panel_x} Y{panel_y}) does not match PATTERN line dimensions "
                    f"(width {_js_num(sheet_width)} X length {_js_num(sheet_length)}, swapped) "
                    "— sheet size may be misread."
                )
        return thickness, warnings
    if panel_match:
        warnings.append(
            "PATTERN line did not restate thickness — value was taken from the PANEL SIZE line instead."
        )
        return _parse_float(panel_match.group(3)), warnings
    raise NcParseError(
        "Could not determine thickness — the PATTERN line did not restate it and there is no "
        "PANEL SIZE line to fall back to",
        source,
    )


def _parse_content_lines(lines: List[str], source: str) -> NcHeader:
    if len(lines) < 2:
        raise NcParseError(
            "Header too short — expected at least a program/PATTERN line and a CADCODE version "
            f"line, got {len(lines)} content line(s)",
            source,
        )
    program_line, version_line = lines[0], lines[1]
    panel_line = lines[2] if len(lines) > 2 else None

    program_match = PROGRAM_LINE_RE.match(program_line)
    if not program_match:
        raise NcParseError(
            'Line 2 does not match the expected "O<program> (PATTERN <sheet> <W> X <L> X '
            f'<thickness> <material...>)" format. Got: "{program_line[:200]}"',
            source,
        )
    program_number, sheet_raw, width_raw, length_raw, inline_raw, material_raw = program_match.groups()
    sheet_width = _parse_float(width_raw)
    sheet_length = _parse_float(length_raw)

    version_match = VERSION_LINE_RE.match(version_line)
    if not version_match:
        raise NcParseError(
            'Line 3 does not match the expected "(CADCODE <version>: <timestamp>)" format. '
            f'Got: "{version_line[:200]}"',
            source,
        )
    cadcode_version, generated_at = version_match.groups()

    warnings: List[str] = []
    version_expected = cadcode_version == KNOWN_CADCODE_VERSION
    if not version_expected:
        warnings.append(
            f'Unexpected CadCode version "{cadcode_version}" (parser was built against '
            f'"{KNOWN_CADCODE_VERSION}"). Header format may have changed — verify parsed fields carefully.'
        )

    panel_match = PANEL_SIZE_LINE_RE.match(panel_line) if panel_line else None
    thickness, thickness_warnings = _resolve_thickness(
        inline_raw, panel_match, sheet_width, sheet_length, source
    )

    return NcHeader(
        program_number=program_number,
        sheet_number=int(sheet_raw),
        sheet_width=sheet_width,
        sheet_length=sheet_length,
        thickness=thickness,
        nominal_thickness=math.floor(thickness) if math.isfinite(thickness) else 0,
        material_raw=material_raw,
        cadcode_version=cadcode_version,
        cadcode_version_expected=version_expected,
        generated_at=generated_at,
        pix_prefix=f"0{program_number}",
        warnings=tuple(warnings + thickness_warnings),
    )


@dataclass(frozen=True)
class CabMasterDims:
    program_number: str
    length: float
    width: float
    thickness: float


def _read_header_text(file_path: str) -> str:
    try:
        with open(file_path, "rb") as handle:
            data = handle.read(HEADER_READ_BYTES)
    except OSError as exc:
        raise NcParseError(f"Cannot open file: {exc}", file_path) from exc
    if not data:
        raise NcParseError("File is empty", file_path)
    return data.decode("utf-8", errors="replace")


def parse_cabmaster_dims(file_path: str) -> Optional[CabMasterDims]:
    """Read the CabMaster header of a ``.nc`` file (first content line).

    Returns ``None`` (never raises) if the file cannot be read or the first
    content line is not ``O<n> ( <L> x <W> x <T> <name> )`` with finite values.
    """
    try:
        lines = _to_content_lines(_read_header_text(file_path))
    except NcParseError:
        return None
    match = CABMASTER_HEADER_RE.match(lines[0]) if lines else None
    if not match:
        return None
    program_number, length_raw, width_raw, thickness_raw = match.groups()
    values = (_parse_float(length_raw), _parse_float(width_raw), _parse_float(thickness_raw))
    if not all(math.isfinite(v) for v in values):
        return None
    return CabMasterDims(program_number, *values)


def parse_nc_header_text(text: str, source: str = "<string input>") -> NcHeader:
    """Parse a CadCode header from an in-memory string."""
    if not isinstance(text, str) or len(text) == 0:
        raise NcParseError("No header text supplied", source)
    return _parse_content_lines(_to_content_lines(text), source)


def parse_nc_file(file_path: str) -> NcHeader:
    """Read only the first ``HEADER_READ_BYTES`` bytes of a ``.nc`` file and parse them."""
    text = _read_header_text(file_path)
    return _parse_content_lines(_to_content_lines(text), file_path)


def _finite_or_none(value: float) -> Optional[float]:
    return value if math.isfinite(value) else None


def _add_sheet(groups: Dict[Tuple[Any, ...], Dict[str, Any]], key: Tuple[Any, ...], row: Dict[str, Any]) -> None:
    """Add one sheet: new group from ``row``, or a copy of the group with sheets + 1."""
    if key in groups:
        groups[key] = {**groups[key], "sheets": groups[key]["sheets"] + 1}
    else:
        groups[key] = {**row, "sheets": 1}


def _filename_fallback(
    path: str,
) -> Tuple[Optional[Tuple[Tuple[Any, ...], Dict[str, Any]]], List[str]]:
    """Material row for a non-CadCode file from its CabMaster header and file name.

    Returns ``((group key, row), warnings)`` or ``(None, [reasons])``.
    """
    name = os.path.basename(path)
    name_match = FILENAME_RE.match(name)
    if not name_match:
        return None, [f'file name "{name}" has no <job>_<code>_<sheet>.nc material code']
    dims = parse_cabmaster_dims(path)
    if dims is None:
        return None, [f'"{name}" has no CabMaster "O<n> ( L x W x T NAME )" header']
    resolved = resolve_code(name_match.group("code"))
    code = resolved["code"]
    thickness, width, length = dims.thickness, dims.width, dims.length
    warnings = [f"{name}: not a CadCode header; material code \"{code}\" taken from the file name."]
    if resolved["warning"]:
        warnings.append(f"{name}: {resolved['warning']}")
    row = {
        "code": code,
        "description": resolved["material"] or code,
        "raw_name": name_match.group("code"),
        "sheets": 1,
        "thickness_mm": thickness,
        "width_mm": width,
        "length_mm": length,
    }
    return (("FN", code, thickness, width, length), row), warnings


def is_extra_side_file(path: str) -> bool:
    """True for a ``_Flip`` / ``_NotNested`` ``.nc`` file (same sheet, other side)."""
    return bool(EXTRA_SIDE_NC_RE.match(os.path.basename(path)))


def _unique_sheet_paths(nc_paths: Iterable[str]) -> List[str]:
    """Dedupe by lower-case basename (first wins) and drop Flip / NotNested files."""
    seen: set = set()
    unique_paths: List[str] = []
    for path in nc_paths:
        key = os.path.basename(path).lower()
        if key not in seen and not is_extra_side_file(path):
            seen.add(key)
            unique_paths.append(path)
    return unique_paths


def _summarise_label_files(nc_paths: List[str]) -> Tuple[Optional[List[Dict[str, Any]]], List[str]]:
    """Materials from the job's ``.ljd`` files, else its ``_pics.xml``.

    The ``.ljd`` result is used only when every ``.ljd`` file parses and each
    material set has as many ``.ljd`` sheets as ``nc_paths`` (sheet files);
    the same sheet count rule applies to the ``_pics.xml`` result.
    First waits (bounded) until the label files stop changing (write race).
    """
    ljd_paths, pics_paths, stable = find_stable_label_files(nc_paths)
    warnings: List[str] = []
    if not stable:
        logger.warning("Label files still changing after the wait; reading them anyway")
        warnings.append("label files still changing after the wait; read anyway")
    if ljd_paths:
        materials, ljd_warnings = summarise_ljd_job(ljd_paths, nc_paths)
        warnings.extend(ljd_warnings)
        if materials is not None:
            return materials, warnings
    if pics_paths:
        materials, pics_warnings = summarise_pics_job(pics_paths, nc_paths)
        warnings.extend(pics_warnings)
        if materials is not None:
            return materials, warnings
    return None, warnings


def _summarise_nc_headers(paths: List[str]) -> Tuple[Optional[List[Dict[str, Any]]], List[str]]:
    warnings: List[str] = []
    groups: Dict[Tuple[Any, ...], Dict[str, Any]] = {}
    for path in paths:
        try:
            header = parse_nc_file(path)
        except NcParseError as exc:
            fallback, fallback_warnings = _filename_fallback(path)
            if fallback is None:
                reason = "; ".join(fallback_warnings)
                logger.warning("Skipping unparseable .nc file: %s (file-name fallback: %s)", exc, reason)
                warnings.append(f"{exc} (file-name fallback: {reason})")
                continue
            warnings.extend(fallback_warnings)
            key, row = fallback
            _add_sheet(groups, key, row)
            continue
        name = os.path.basename(path)
        warnings.extend(f"{name}: {w}" for w in header.warnings)

        thickness = _finite_or_none(header.thickness)
        width = _finite_or_none(header.sheet_width)
        length = _finite_or_none(header.sheet_length)
        key = (normalise_material(header.material_raw), thickness, width, length)
        row = groups.get(key) or {
            "code": resolve_material(header.material_raw)["code"],
            "description": header.material_raw,
            "raw_name": header.material_raw,
            "sheets": 1,
            "thickness_mm": thickness,
            "width_mm": width,
            "length_mm": length,
        }
        _add_sheet(groups, key, row)

    if not groups:
        return None, warnings
    return list(groups.values()), warnings


def summarise_job_materials(
    nc_paths: Iterable[str],
) -> Tuple[Optional[List[Dict[str, Any]]], List[str]]:
    """Build the ``materials[]`` list for a ``files_ready`` event.

    - No ``.nc`` sheet files (after Flip / NotNested are dropped) -> ``None``.
    - ``.ljd`` files in the ``.nc`` folders win (``ljd_materials``), then
      ``_pics.xml``; their warnings are kept if the job falls through.
    - Else the ``.nc`` headers: dedupe paths by lower-case basename (first
      wins), 1 file = 1 sheet, group by (normalised material, thickness,
      width, length) in first-seen order. Non-CadCode file: file-name
      fallback (CabMaster dims + file-name code), group key
      ``("FN", code, thickness, width, length)``.
    - Skip files with no fallback with a WARNING log; all bad -> ``None``.

    Returns ``(materials or None, warnings)``.
    """
    unique_paths = _unique_sheet_paths(nc_paths)
    if not unique_paths:
        return None, []
    materials, warnings = _summarise_label_files(unique_paths)
    if materials is not None:
        return materials, warnings
    nc_materials, nc_warnings = _summarise_nc_headers(unique_paths)
    return nc_materials, warnings + nc_warnings
