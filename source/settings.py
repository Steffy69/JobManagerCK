"""Persistent user settings for JobManagerCK v2.1.

Immutable AppSettings dataclass with atomic JSON persistence.
Paths default to ~/.jobmanager/settings.json but can be overridden for tests.
"""

from __future__ import annotations

import json
import logging
import os
from dataclasses import asdict, dataclass, field, replace
from typing import Any, Optional
from urllib.parse import urlsplit

logger = logging.getLogger(__name__)

SETTINGS_DIR = os.path.join(os.path.expanduser("~"), ".jobmanager")
SETTINGS_PATH = os.path.join(SETTINGS_DIR, "settings.json")

_MIN_PRINT_DELAY = 0.5
_MAX_PRINT_DELAY = 30.0
_MIN_POLL_INTERVAL_MS = 1000
_MIN_FONT_SIZE = 7
_MAX_FONT_SIZE = 24

#: CK OPS moved to HTTPS through Tailscale (CK OPS 1.7). The old plain-http
#: addresses map to the new name when settings load, so no PC needs a hand edit.
CKOPS_HTTPS_URL = "https://ck-server.tailfe2ba2.ts.net"
_OLD_CKOPS_URLS = frozenset({"http://192.168.0.250:8000", "http://100.115.37.22:8000"})
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})


@dataclass(frozen=True)
class AppSettings:
    reverse_order: bool = True
    # Pause after each LABEL is sent. Paces submissions into the third-party
    # .ljd handler so spool order stays intact. 2.0 is the historically safe
    # value; lower it only after a supervised run on the physical GC420D.
    print_delay_seconds: float = 2.0
    # Pause after each SEPARATOR is sent. Separators are raw ZPL written
    # straight into the printer's small internal buffer, and a misplaced
    # separator silently mis-batches boards — keep this conservative.
    separator_delay_seconds: float = 2.0
    # Sticky per-job material order. Starts with WHMR as the built-in
    # fallback — the PrintOrderDialog grows this tuple over time as the
    # user confirms per-job orders, reflecting their last-used preference.
    material_priority: tuple[str, ...] = ("WHMR",)
    print_separators: bool = True
    auto_mark_printed: bool = False
    status_poll_interval_ms: int = 10000
    zebra_printer_name: str = ""
    # Application-wide text size in points; 0 means "system default".
    # Accessibility knob — the workshop PC is read at arm's length.
    ui_font_size: int = 0
    # CK OPS client (Phase E). Dormant unless enabled by hand in
    # settings.json. The key is never shown in repr() and never logged.
    ckops_enabled: bool = False
    ckops_url: str = ""
    ckops_api_key: str = field(default="", repr=False)


def _clamp_delay(value: Any) -> float:
    try:
        delay = float(value)
    except (TypeError, ValueError):
        return AppSettings().print_delay_seconds
    if delay < _MIN_PRINT_DELAY:
        return _MIN_PRINT_DELAY
    if delay > _MAX_PRINT_DELAY:
        return _MAX_PRINT_DELAY
    return delay


def _clamp_poll_interval(value: Any) -> int:
    try:
        interval = int(value)
    except (TypeError, ValueError):
        return AppSettings().status_poll_interval_ms
    if interval < _MIN_POLL_INTERVAL_MS:
        return _MIN_POLL_INTERVAL_MS
    return interval


def _clamp_font_size(value: Any) -> int:
    """Clamp a UI font size: 0 = system default, otherwise 7-24 points."""
    try:
        size = int(value)
    except (TypeError, ValueError):
        return AppSettings().ui_font_size
    if size <= 0:
        return 0
    if size < _MIN_FONT_SIZE:
        return _MIN_FONT_SIZE
    if size > _MAX_FONT_SIZE:
        return _MAX_FONT_SIZE
    return size


def _coerce_material_priority(value: Any) -> tuple[str, ...]:
    if isinstance(value, (list, tuple)):
        return tuple(str(item) for item in value)
    return AppSettings().material_priority


def _valid_ckops_url(url: str) -> bool:
    """True for an https URL with a host. Plain http only to this PC: the API key must not cross the network in clear."""
    try:
        parts = urlsplit(url)
        host = parts.hostname
    except ValueError:
        return False
    if not parts.netloc or not host:
        return False
    return parts.scheme == "https" or (parts.scheme == "http" and host in _LOOPBACK_HOSTS)


def _ckops_fields(data: dict[str, Any]) -> dict[str, Any]:
    """Read and check the CK OPS fields. Never logs the URL or the key.

    A bad URL or an empty key turns the client off with a WARNING; the
    URL and key are kept so the user can fix the file.
    """
    raw_url = data.get("ckops_url", "")
    raw_key = data.get("ckops_api_key", "")
    url = raw_url.strip().rstrip("/") if isinstance(raw_url, str) else ""
    if url in _OLD_CKOPS_URLS:
        url = CKOPS_HTTPS_URL
    key = raw_key.strip() if isinstance(raw_key, str) else ""
    enabled = data.get("ckops_enabled", False) is True
    if enabled and not _valid_ckops_url(url):
        logger.warning("CK OPS disabled: ckops_url is missing or not valid")
        enabled = False
    if enabled and not key:
        logger.warning("CK OPS disabled: ckops_api_key is empty")
        enabled = False
    return {"ckops_enabled": enabled, "ckops_url": url, "ckops_api_key": key}


def _from_dict(data: dict[str, Any]) -> AppSettings:
    defaults = AppSettings()
    return AppSettings(
        **_ckops_fields(data),
        reverse_order=bool(data.get("reverse_order", defaults.reverse_order)),
        print_delay_seconds=_clamp_delay(
            data.get("print_delay_seconds", defaults.print_delay_seconds)
        ),
        separator_delay_seconds=_clamp_delay(
            data.get(
                "separator_delay_seconds", defaults.separator_delay_seconds
            )
        ),
        material_priority=_coerce_material_priority(
            data.get("material_priority", defaults.material_priority)
        ),
        print_separators=bool(
            data.get("print_separators", defaults.print_separators)
        ),
        auto_mark_printed=bool(
            data.get("auto_mark_printed", defaults.auto_mark_printed)
        ),
        status_poll_interval_ms=_clamp_poll_interval(
            data.get("status_poll_interval_ms", defaults.status_poll_interval_ms)
        ),
        zebra_printer_name=str(
            data.get("zebra_printer_name", defaults.zebra_printer_name)
        ),
        ui_font_size=_clamp_font_size(
            data.get("ui_font_size", defaults.ui_font_size)
        ),
    )


def _to_dict(settings: AppSettings) -> dict[str, Any]:
    data = asdict(settings)
    data["material_priority"] = list(settings.material_priority)
    return data


def load_settings(path: Optional[str] = None) -> AppSettings:
    target = path or SETTINGS_PATH
    if not os.path.exists(target):
        return AppSettings()
    try:
        with open(target, "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, json.JSONDecodeError) as exc:
        logger.warning("Failed to load settings from %s: %s", target, exc)
        return AppSettings()
    if not isinstance(data, dict):
        logger.warning("Settings file %s did not contain a JSON object", target)
        return AppSettings()
    return _from_dict(data)


def save_settings(settings: AppSettings, path: Optional[str] = None) -> None:
    target = path or SETTINGS_PATH
    target_dir = os.path.dirname(target)
    if target_dir:
        os.makedirs(target_dir, exist_ok=True)
    tmp_path = target + ".tmp"
    try:
        with open(tmp_path, "w", encoding="utf-8") as fh:
            json.dump(_to_dict(settings), fh, indent=2)
        os.replace(tmp_path, target)
    finally:
        if os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except OSError:
                pass


def update_settings(current: AppSettings, **changes: Any) -> AppSettings:
    return replace(current, **changes)
