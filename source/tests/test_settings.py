"""Tests for source/settings.py."""

from __future__ import annotations

import json
import os
from dataclasses import FrozenInstanceError

import pytest

import settings as settings_module
from settings import (
    AppSettings,
    load_settings,
    save_settings,
    update_settings,
)


def test_default_settings():
    defaults = AppSettings()
    assert defaults.reverse_order is True
    assert defaults.print_delay_seconds == 2.0
    # v2.1: default is just WHMR-first — the PrintOrderDialog grows this
    # tuple as the user confirms per-job material orders.
    assert defaults.material_priority == ("WHMR",)
    assert isinstance(defaults.material_priority, tuple)
    assert defaults.print_separators is True
    assert defaults.auto_mark_printed is False
    assert defaults.status_poll_interval_ms == 10000
    assert defaults.zebra_printer_name == ""


def test_frozen_dataclass():
    defaults = AppSettings()
    with pytest.raises(FrozenInstanceError):
        defaults.reverse_order = False  # type: ignore[misc]


def test_save_and_load_roundtrip(tmp_path):
    path = str(tmp_path / "settings.json")
    original = AppSettings(
        reverse_order=False,
        print_delay_seconds=5.5,
        material_priority=("A", "B", "C"),
        print_separators=False,
        auto_mark_printed=True,
        status_poll_interval_ms=15000,
        zebra_printer_name="ZD420",
    )
    save_settings(original, path=path)
    loaded = load_settings(path=path)
    assert loaded == original


def test_load_missing_file_returns_defaults(tmp_path):
    path = str(tmp_path / "does_not_exist.json")
    loaded = load_settings(path=path)
    assert loaded == AppSettings()


def test_load_malformed_json_returns_defaults(tmp_path):
    path = tmp_path / "settings.json"
    path.write_text("{not valid json", encoding="utf-8")
    loaded = load_settings(path=str(path))
    assert loaded == AppSettings()


def test_load_partial_json_uses_defaults_for_missing_fields(tmp_path):
    path = tmp_path / "settings.json"
    path.write_text(
        json.dumps({"reverse_order": False, "zebra_printer_name": "ZD420"}),
        encoding="utf-8",
    )
    loaded = load_settings(path=str(path))
    defaults = AppSettings()
    assert loaded.reverse_order is False
    assert loaded.zebra_printer_name == "ZD420"
    assert loaded.print_delay_seconds == defaults.print_delay_seconds
    assert loaded.material_priority == defaults.material_priority
    assert loaded.print_separators == defaults.print_separators
    assert loaded.auto_mark_printed == defaults.auto_mark_printed
    assert loaded.status_poll_interval_ms == defaults.status_poll_interval_ms


def test_load_clamps_invalid_delay(tmp_path):
    path = tmp_path / "settings.json"
    path.write_text(json.dumps({"print_delay_seconds": -5}), encoding="utf-8")
    assert load_settings(path=str(path)).print_delay_seconds == 0.5

    path.write_text(json.dumps({"print_delay_seconds": 999}), encoding="utf-8")
    assert load_settings(path=str(path)).print_delay_seconds == 30.0


def test_load_clamps_invalid_poll_interval(tmp_path):
    path = tmp_path / "settings.json"
    path.write_text(json.dumps({"status_poll_interval_ms": 100}), encoding="utf-8")
    assert load_settings(path=str(path)).status_poll_interval_ms == 1000


def test_load_converts_material_priority_list_to_tuple(tmp_path):
    path = tmp_path / "settings.json"
    path.write_text(
        json.dumps({"material_priority": ["X", "Y", "Z"]}),
        encoding="utf-8",
    )
    loaded = load_settings(path=str(path))
    assert loaded.material_priority == ("X", "Y", "Z")
    assert isinstance(loaded.material_priority, tuple)


def test_save_creates_directory(tmp_path):
    nested_dir = tmp_path / "nested" / "dir" / "that" / "does_not_exist"
    path = str(nested_dir / "settings.json")
    assert not nested_dir.exists()
    save_settings(AppSettings(), path=path)
    assert os.path.exists(path)


def test_save_is_atomic(tmp_path):
    path = tmp_path / "settings.json"
    save_settings(AppSettings(), path=str(path))
    tmp_file = tmp_path / "settings.json.tmp"
    assert not tmp_file.exists()
    assert path.exists()


def test_update_settings_returns_new_instance():
    original = AppSettings()
    updated = update_settings(original, reverse_order=False, zebra_printer_name="ZD420")
    assert original.reverse_order is True
    assert original.zebra_printer_name == ""
    assert updated.reverse_order is False
    assert updated.zebra_printer_name == "ZD420"
    assert updated is not original


def test_default_path_constants_use_home_dir():
    assert settings_module.SETTINGS_DIR == os.path.join(
        os.path.expanduser("~"), ".jobmanager"
    )
    assert settings_module.SETTINGS_PATH == os.path.join(
        settings_module.SETTINGS_DIR, "settings.json"
    )


def test_font_size_clamping(tmp_path):
    """0 = system default; anything else lands in the readable 7-24 range."""
    import json

    path = tmp_path / "settings.json"
    for raw, expected in [
        (0, 0), (-3, 0), (3, 7), (14, 14), (100, 24), ("abc", 0),
    ]:
        path.write_text(json.dumps({"ui_font_size": raw}))
        assert load_settings(str(path)).ui_font_size == expected, raw


def test_font_size_roundtrip(tmp_path):
    path = tmp_path / "settings.json"
    save_settings(update_settings(AppSettings(), ui_font_size=14), str(path))
    assert load_settings(str(path)).ui_font_size == 14


# -- CK OPS client settings (Phase E) ----------------------------------------

_CKOPS_KEY = "sk-test-secret-abcdef"


def _write(path, data):
    path.write_text(json.dumps(data), encoding="utf-8")


def test_ckops_defaults_are_off():
    defaults = AppSettings()
    assert defaults.ckops_enabled is False
    assert defaults.ckops_url == ""
    assert defaults.ckops_api_key == ""


def test_ckops_old_settings_file_loads_disabled(tmp_path):
    path = tmp_path / "settings.json"
    _write(path, {"reverse_order": False, "zebra_printer_name": "ZD420"})
    loaded = load_settings(path=str(path))
    assert loaded.ckops_enabled is False
    assert loaded.ckops_url == ""
    assert loaded.ckops_api_key == ""
    assert loaded.zebra_printer_name == "ZD420"


def test_ckops_valid_config_enabled_and_url_trailing_slash_stripped(tmp_path):
    path = tmp_path / "settings.json"
    _write(path, {
        "ckops_enabled": True,
        "ckops_url": "https://ckops.example.test/",
        "ckops_api_key": _CKOPS_KEY,
    })
    loaded = load_settings(path=str(path))
    assert loaded.ckops_enabled is True
    assert loaded.ckops_url == "https://ckops.example.test"
    assert loaded.ckops_api_key == _CKOPS_KEY


@pytest.mark.parametrize(
    "url", ["", "ckops.example.test", "ftp://ckops.example.test", "https://", 42]
)
def test_ckops_bad_url_disables_with_warning(tmp_path, caplog, url):
    path = tmp_path / "settings.json"
    _write(path, {
        "ckops_enabled": True, "ckops_url": url, "ckops_api_key": _CKOPS_KEY,
    })
    with caplog.at_level("WARNING"):
        loaded = load_settings(path=str(path))
    assert loaded.ckops_enabled is False
    assert "CK OPS disabled" in caplog.text
    assert _CKOPS_KEY not in caplog.text


@pytest.mark.parametrize("key", ["", "   ", None, 123])
def test_ckops_empty_key_disables_with_warning(tmp_path, caplog, key):
    path = tmp_path / "settings.json"
    _write(path, {
        "ckops_enabled": True,
        "ckops_url": "https://ckops.example.test",
        "ckops_api_key": key,
    })
    with caplog.at_level("WARNING"):
        loaded = load_settings(path=str(path))
    assert loaded.ckops_enabled is False
    assert "ckops_api_key" in caplog.text
    assert "https://ckops.example.test" not in caplog.text


def test_ckops_enabled_must_be_true_boolean(tmp_path):
    path = tmp_path / "settings.json"
    _write(path, {
        "ckops_enabled": "yes",
        "ckops_url": "https://ckops.example.test",
        "ckops_api_key": _CKOPS_KEY,
    })
    assert load_settings(path=str(path)).ckops_enabled is False


def test_ckops_key_not_in_repr():
    s = AppSettings(ckops_api_key=_CKOPS_KEY)
    assert _CKOPS_KEY not in repr(s)
    assert "ckops_api_key" not in repr(s)


def test_ckops_roundtrip_keeps_key(tmp_path):
    path = str(tmp_path / "settings.json")
    original = AppSettings(
        ckops_enabled=True,
        ckops_url="https://ckops.example.test",
        ckops_api_key=_CKOPS_KEY,
    )
    save_settings(original, path=path)
    assert load_settings(path=path) == original


def test_ckops_settings_dialog_update_keeps_ckops_fields():
    original = AppSettings(
        ckops_enabled=True,
        ckops_url="https://ckops.example.test",
        ckops_api_key=_CKOPS_KEY,
    )
    updated = update_settings(original, reverse_order=False)
    assert updated.ckops_enabled is True
    assert updated.ckops_api_key == _CKOPS_KEY


@pytest.mark.parametrize("old", ["http://192.168.0.250:8000", "http://100.115.37.22:8000/"])
def test_ckops_old_http_url_moves_to_https(tmp_path, old):
    path = tmp_path / "settings.json"
    _write(path, {"ckops_enabled": True, "ckops_url": old, "ckops_api_key": _CKOPS_KEY})
    loaded = load_settings(path=str(path))
    assert loaded.ckops_url == "https://ck-server.tailfe2ba2.ts.net"
    assert loaded.ckops_enabled is True


@pytest.mark.parametrize(
    "url,ok",
    [
        ("http://ckops.example.test", False),
        ("http://192.168.0.99:8000", False),
        ("http://127.0.0.1:8000", True),
        ("http://localhost:8000", True),
        ("https://ckops.example.test", True),
    ],
)
def test_ckops_plain_http_only_to_this_pc(tmp_path, url, ok):
    path = tmp_path / "settings.json"
    _write(path, {"ckops_enabled": True, "ckops_url": url, "ckops_api_key": _CKOPS_KEY})
    assert load_settings(path=str(path)).ckops_enabled is ok
