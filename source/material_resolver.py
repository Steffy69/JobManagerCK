"""Material resolution: raw ``.nc`` header material string -> CK short code.

1:1 port of ``resolveMaterial``, ``normaliseMaterial``, ``proposeCodeForDecor``,
``buildMaterialGroups`` and the extract helpers from the CK OPS
``frontend/electron/cadcode/material-resolver.js``. ``applyOverride`` and
``classify.js`` are deliberately not ported (Phase E build plan): JobManagerCK
only reports materials, it never confirms or overrides them.

Difference from the JS: an unknown material has ``group = None`` because the
carcass/non-carcass classifier (``classify.js``) is not ported.

The canonical map ships as ``data/canonical_materials.json`` (bundled by
PyInstaller; resolved through ``sys._MEIPASS`` in the frozen exe). It is
loaded lazily, once. If it cannot be loaded, every material resolves as
``unknown`` and an ERROR is logged -- this module never raises.
"""

from __future__ import annotations

import json
import logging
import os
import re
import sys
import threading
from typing import Any, Dict, Iterable, List, Mapping, NamedTuple, Optional, Tuple

logger = logging.getLogger(__name__)

CANONICAL_FILENAME = "canonical_materials.json"

_SUBSTRATE_RE = re.compile(r"\b(HMRPB|MRMDF|MDF)\b", re.ASCII)
_THICKNESS_RE = re.compile(r"\b(\d{2}(?:\.\d)?)\b", re.ASCII)
_DECOR_RE = re.compile(r"(?:HMRPB|MRMDF|MDF)\s+[\d.]+\s+(.*)$", re.IGNORECASE | re.ASCII)
_NON_ALNUM_RE = re.compile(r"[^A-Za-z0-9 ]")
_WHITESPACE_RE = re.compile(r"\s+")
_VOWELS = "aeiouAEIOU"

_index_lock = threading.Lock()
_index: Optional[Dict[str, Mapping[str, Any]]] = None
_code_index_lock = threading.Lock()
_code_index: Optional["_CodeIndex"] = None


def canonical_materials_path() -> str:
    """Return the path of the bundled canonical materials JSON.

    In a PyInstaller build the data file sits under ``sys._MEIPASS/data``;
    from source it sits next to this module in ``data/``.
    """
    base = getattr(sys, "_MEIPASS", None) or os.path.dirname(os.path.abspath(__file__))
    return os.path.join(base, "data", CANONICAL_FILENAME)


def load_canonical_materials(path: Optional[str] = None) -> Dict[str, Mapping[str, Any]]:
    """Load the canonical map and index it by normalised material string.

    Raises ``OSError`` / ``ValueError`` on a missing or malformed file; the
    lazy accessor below turns that into an ERROR log and an empty index.
    """
    target = path or canonical_materials_path()
    with open(target, "r", encoding="utf-8") as handle:
        data = json.load(handle)
    materials = data.get("materials") if isinstance(data, dict) else None
    if not isinstance(materials, list):
        raise ValueError(f"{target}: 'materials' is not a list")
    index: Dict[str, Mapping[str, Any]] = {}
    for entry in materials:
        if isinstance(entry, dict) and "material" in entry:
            index[normalise_material(entry["material"])] = entry
    return index


def _get_index() -> Dict[str, Mapping[str, Any]]:
    global _index
    with _index_lock:
        if _index is None:
            try:
                _index = load_canonical_materials()
            except (OSError, ValueError) as exc:
                logger.error("Cannot load canonical materials map: %s", exc)
                _index = {}
        return _index


def normalise_material(material: Any) -> str:
    """Upper-case, single-space, trimmed. Substrate and thickness are kept."""
    text = "" if material is None else str(material)
    return _WHITESPACE_RE.sub(" ", text.upper()).strip()


def resolve_material(material_raw: str) -> Dict[str, Any]:
    """Resolve one raw header material string to a code (never raises).

    Returns a new dict: ``status`` (resolved | needs_review | unknown),
    ``material_raw``, ``code``, ``group``, ``needs_review``, ``supplier``,
    ``substrate``, ``thickness``, ``decor`` and, when review is needed,
    ``reason``.
    """
    entry = _get_index().get(normalise_material(material_raw))

    if entry is not None:
        needs_review = bool(entry.get("needsReview"))
        result: Dict[str, Any] = {
            "status": "needs_review" if needs_review else "resolved",
            "material_raw": material_raw,
            "code": entry.get("proposedCode") if needs_review else entry.get("canonicalCode"),
            "group": entry.get("group"),
            "needs_review": needs_review,
            "supplier": entry.get("supplier"),
            "substrate": entry.get("substrate"),
            "thickness": entry.get("thickness"),
            "decor": entry.get("decor"),
        }
        if needs_review:
            result["reason"] = (
                f'Code "{entry.get("canonicalCode")}" was historically shared by more than '
                f'one material; "{entry.get("proposedCode")}" is proposed but must be confirmed.'
            )
        return result

    decor = extract_decor(material_raw)
    return {
        "status": "unknown",
        "material_raw": material_raw,
        "code": propose_code_for_decor(decor or material_raw),
        "group": None,
        "needs_review": True,
        "supplier": None,
        "substrate": extract_substrate(material_raw),
        "thickness": extract_thickness(material_raw),
        "decor": decor or None,
        "reason": "Material not seen in the job archive — confirm the code before cutting.",
    }


class _CodeIndex(NamedTuple):
    """Upper-case code -> canonical entries (canonical and observed codes)."""

    canonical: Dict[str, Tuple[Mapping[str, Any], ...]]
    observed: Dict[str, Tuple[Mapping[str, Any], ...]]


def _build_code_index(entries: Iterable[Mapping[str, Any]]) -> _CodeIndex:
    canonical: Dict[str, List[Mapping[str, Any]]] = {}
    observed: Dict[str, List[Mapping[str, Any]]] = {}
    for entry in entries:
        code = entry.get("canonicalCode")
        if isinstance(code, str) and code:
            canonical.setdefault(code.upper(), []).append(entry)
        for item in entry.get("observedCodes") or ():
            seen = item.get("code") if isinstance(item, Mapping) else None
            if isinstance(seen, str) and seen:
                bucket = observed.setdefault(seen.upper(), [])
                if not any(e is entry for e in bucket):
                    bucket.append(entry)
    return _CodeIndex(
        canonical={k: tuple(v) for k, v in canonical.items()},
        observed={k: tuple(v) for k, v in observed.items()},
    )


def _get_code_index() -> _CodeIndex:
    global _code_index
    with _code_index_lock:
        if _code_index is None:
            _code_index = _build_code_index(_get_index().values())
        return _code_index


def _entry_code(entry: Mapping[str, Any]) -> str:
    if entry.get("needsReview") and entry.get("proposedCode"):
        return str(entry["proposedCode"])
    return str(entry.get("canonicalCode"))


def _code_result(
    status: str, code: str, material: Optional[str], warning: Optional[str]
) -> Dict[str, Any]:
    return {"status": status, "code": code, "material": material, "warning": warning}


def resolve_code(code: Any) -> Dict[str, Any]:
    """Resolve a short code taken from a ``.nc`` file name (never raises).

    Matching is case-insensitive against ``canonicalCode`` and
    ``observedCodes[].code`` of the canonical map:

    - exact canonical match wins: that entry's ``canonicalCode`` (or its
      ``proposedCode`` if it needs review). If several entries share the
      canonical code, entries that need no review are preferred; if more
      than one is still left, the canonical code is sent with no material.
    - else exactly one entry has the code as an observed code: that entry's
      code (``proposedCode`` if it needs review).
    - else (several or no observed matches): the code upper case, with a
      warning. The backend makes an unmapped placeholder for it.

    Returns a new dict: ``status`` (resolved | needs_review | ambiguous |
    unknown), ``code``, ``material`` (canonical material string or None) and
    ``warning`` (str or None).
    """
    raw = "" if code is None else str(code).strip()
    upper = raw.upper()
    if not upper:
        return _code_result("unknown", upper, None, "Empty material code in file name.")
    index = _get_code_index()

    canonical = index.canonical.get(upper, ())
    if canonical:
        preferred = [e for e in canonical if not e.get("needsReview")] or list(canonical)
        if len(preferred) == 1:
            entry = preferred[0]
            needs_review = bool(entry.get("needsReview"))
            return _code_result(
                "needs_review" if needs_review else "resolved",
                _entry_code(entry),
                entry.get("material"),
                (
                    f'Code "{raw}" needs review; proposed code "{_entry_code(entry)}" was used.'
                    if needs_review
                    else None
                ),
            )
        return _code_result(
            "ambiguous",
            str(preferred[0].get("canonicalCode")),
            None,
            f'Code "{raw}" is the canonical code of {len(preferred)} materials; material not known.',
        )

    observed = index.observed.get(upper, ())
    if len(observed) == 1:
        entry = observed[0]
        needs_review = bool(entry.get("needsReview"))
        return _code_result(
            "needs_review" if needs_review else "resolved",
            _entry_code(entry),
            entry.get("material"),
            f'Code "{raw}" needs review; proposed code "{_entry_code(entry)}" was used.'
            if needs_review
            else None,
        )
    if observed:
        return _code_result(
            "ambiguous",
            upper,
            None,
            f'Code "{raw}" was used for {len(observed)} materials; sent as "{upper}" (unmapped).',
        )
    return _code_result(
        "unknown", upper, None, f'Code "{raw}" is not in the canonical map; sent as "{upper}" (unmapped).'
    )


def build_material_groups(headers: Iterable[Mapping[str, Any]]) -> List[Dict[str, Any]]:
    """Group headers (``material_raw``, ``sheet_number``) by material, resolve each once."""
    groups: Dict[str, Dict[str, Any]] = {}
    for header in headers:
        key = normalise_material(header["material_raw"])
        if key not in groups:
            groups[key] = {"resolution": resolve_material(header["material_raw"]), "sheets": []}
        groups[key]["sheets"].append(header["sheet_number"])
    return [
        {
            **group["resolution"],
            "sheet_numbers": sorted(group["sheets"]),
            "sheet_count": len(group["sheets"]),
        }
        for group in groups.values()
    ]


def extract_substrate(material: Any) -> Optional[str]:
    match = _SUBSTRATE_RE.search(("" if material is None else str(material)).upper())
    return match.group(1) if match else None


def extract_thickness(material: Any) -> Optional[float]:
    match = _THICKNESS_RE.search("" if material is None else str(material))
    return float(match.group(1)) if match else None


def extract_decor(material: Any) -> str:
    """Everything after ``<substrate> <thickness>`` is the decor name."""
    match = _DECOR_RE.search("" if material is None else str(material))
    return match.group(1).strip() if match else ""


def _shorten_word(word: str) -> str:
    titled = word[:1].upper() + word[1:].lower()
    if len(titled) <= 4:
        return titled
    seen_vowel = False
    out = []
    for ch in titled:
        if ch in _VOWELS:
            if seen_vowel:
                continue
            seen_vowel = True
        out.append(ch)
    return "".join(out)[:6]


def propose_code_for_decor(decor: Any) -> str:
    """Propose a short code for an unseen decor ("SUBLIME TEAK" -> "SublmTeak")."""
    text = _NON_ALNUM_RE.sub(" ", "" if decor is None else str(decor))
    words = [w for w in _WHITESPACE_RE.split(text) if w]
    if not words:
        return "NEW"
    return "".join(_shorten_word(w) for w in words)[:12]
