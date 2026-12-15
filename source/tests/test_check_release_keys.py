"""scripts/release.sh stops before the build when the pinned keys are empty or malformed."""

from __future__ import annotations

import base64
import hashlib
import re
from pathlib import Path

import check_release_keys

RELEASE_SH = Path(__file__).resolve().parents[2] / "scripts" / "release.sh"


def _entry(raw: bytes = b"\x01" * 32, key_id: str | None = None) -> dict:
    return {"key_id": key_id or hashlib.sha256(raw).hexdigest()[:16],
            "public_key": base64.b64encode(raw).decode(), "role": "primary"}


def test_empty_keys_stop_the_release(capsys):
    assert check_release_keys.main({"format": 1, "keys": []}) == 1
    assert "no release key is pinned" in capsys.readouterr().err


def test_malformed_keys_stop_the_release(capsys):
    assert check_release_keys.main({"format": 1, "keys": [_entry(key_id="0" * 16)]}) == 1
    assert check_release_keys.main({"format": 1, "keys": [{"key_id": "x", "public_key": "AAAA", "role": "primary"}]}) == 1
    assert check_release_keys.main({"keys": []}) == 1


def test_good_keys_pass():
    assert check_release_keys.main({"format": 1, "keys": [_entry()]}) == 0


def test_release_sh_runs_the_guard_before_the_build():
    text = RELEASE_SH.read_text(encoding="utf-8")
    guard = text.index("check_release_keys.py")
    assert guard < text.index("PyInstaller") and guard < text.index("Bumping CURRENT_VERSION")
    assert re.search(r'"\$PYTHON" "\$SOURCE_DIR/check_release_keys.py"', text)
