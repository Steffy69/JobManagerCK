"""Signed JobManagerCK updates: update_verify.py and the checker's use of it."""

from __future__ import annotations

import base64
import hashlib
import json
import sys
import types
from pathlib import Path

import pytest

pytest.importorskip("cryptography")
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey  # noqa: E402
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat  # noqa: E402

import update_verify  # noqa: E402
from update_verify import UpdateRefused, key_id_for, verify_manifest  # noqa: E402

VECTORS = json.loads((Path(__file__).parent / "fixtures" / "release_vectors.json").read_text(encoding="utf-8"))
EXE = b"MZ new JobManager"


def _key():
    private = Ed25519PrivateKey.generate()
    raw = private.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)
    entry = {"key_id": key_id_for(raw), "public_key": base64.b64encode(raw).decode(), "role": "primary"}
    return private, entry


KEY, ENTRY = _key()
OTHER, _ = _key()
KEYS = {"format": 1, "keys": [ENTRY]}


def _signed(version="2.5.0", product="jobmanagerck", file="JobManager.exe", payload=EXE, key=KEY, kid=None):
    manifest = json.dumps({
        "format": 1, "product": product, "version": version, "file": file, "size": len(payload),
        "sha256": hashlib.sha256(payload).hexdigest(), "released_utc": "2026-12-15T00:00:00Z",
    }).encode()
    sig = json.dumps({"format": 1, "key_id": kid or ENTRY["key_id"],
                      "sig": base64.b64encode(key.sign(manifest)).decode()}).encode()
    return manifest, sig


# The CK OPS vectors, seen by JobManagerCK: only a good jobmanagerck manifest passes.
@pytest.mark.parametrize("case", [c for c in VECTORS["cases"] if c["name"] != "wrong-product"], ids=lambda c: c["name"])
def test_shared_vectors(case):
    run = lambda: verify_manifest(case["manifest"].encode(), case["sig"].encode(), VECTORS["keys"], "JobManager.exe")  # noqa: E731
    if case["ok"] and case["product"] == "jobmanagerck":
        assert run()["product"] == "jobmanagerck"
    else:
        with pytest.raises(UpdateRefused):
            run()


def test_good_release_passes():
    m = verify_manifest(*_signed(), KEYS, "JobManager.exe")
    assert m["sha256"] == hashlib.sha256(EXE).hexdigest()


@pytest.mark.parametrize("kwargs,reason", [
    ({"key": OTHER}, "does not match"),
    ({"product": "ckops-desktop"}, "another product"),
    ({"file": "Evil.exe"}, "file name"),
    ({"version": "2.5"}, "x.y.z"),
])
def test_bad_releases_are_refused(kwargs, reason):
    with pytest.raises(UpdateRefused, match=reason):
        verify_manifest(*_signed(**kwargs), KEYS, "JobManager.exe")


def test_tampered_manifest_is_refused():
    manifest, sig = _signed()
    with pytest.raises(UpdateRefused, match="does not match"):
        verify_manifest(manifest.replace(b"2.5.0", b"9.5.0"), sig, KEYS, "JobManager.exe")


def test_no_pinned_key_refuses_everything():
    with pytest.raises(UpdateRefused, match="no release key"):
        verify_manifest(*_signed(), {"format": 1, "keys": []}, "JobManager.exe")


def test_shipped_keys_are_well_formed():
    from release_keys import RELEASE_KEYS

    assert RELEASE_KEYS["format"] == 1
    if RELEASE_KEYS["keys"]:
        update_verify.parse_keys(RELEASE_KEYS)


# --------------------------------------------------------------- checker


class _Resp:
    def __init__(self, body: bytes = b"", data=None, status=200):
        self._body = body
        self._data = data
        self.status_code = status
        self.headers = {"ETag": "e1"}

    def raise_for_status(self):
        pass

    def json(self):
        return self._data

    def iter_content(self, chunk_size=8192):
        yield self._body


def _github(monkeypatch, tag, assets: dict[str, bytes]):
    release = {"tag_name": tag, "body": "notes", "assets": [
        {"name": n, "browser_download_url": f"https://gh/{n}", "size": len(b)} for n, b in assets.items()]}

    def get(url, **kwargs):
        if url.startswith("https://api.github.com"):
            return _Resp(data=release)
        return _Resp(body=assets[url.rsplit("/", 1)[1]])

    monkeypatch.setitem(sys.modules, "requests", types.SimpleNamespace(get=get, RequestException=Exception))


@pytest.fixture()
def checker(monkeypatch, tmp_path):
    pytest.importorskip("PyQt5.QtWidgets")
    from PyQt5.QtWidgets import QApplication

    QApplication.instance() or QApplication([])
    import updater

    monkeypatch.setattr(updater, "RELEASE_KEYS", KEYS)
    monkeypatch.setattr(updater, "CURRENT_VERSION", "2.4.2")
    monkeypatch.setattr(updater, "CHECK_CACHE_PATH", str(tmp_path / "c.json"))
    c = updater.UpdateChecker(force=True)
    got = {"available": [], "error": [], "current": []}
    c.update_available.connect(got["available"].append)
    c.error.connect(got["error"].append)
    c.up_to_date.connect(got["current"].append)
    return c, got


def test_checker_offers_a_signed_release_with_its_hash(checker, monkeypatch):
    manifest, sig = _signed()
    _github(monkeypatch, "v2.5.0", {"JobManager.exe": EXE, "jobmanager-manifest.json": manifest,
                                    "jobmanager-manifest.json.sig": sig})
    c, got = checker
    c.run()
    assert got["error"] == []
    info = got["available"][0]
    assert info["sha256"] == hashlib.sha256(EXE).hexdigest()
    assert info["size"] == len(EXE)


def test_checker_refuses_an_unsigned_release(checker, monkeypatch):
    _github(monkeypatch, "v2.5.0", {"JobManager.exe": EXE})
    c, got = checker
    c.run()
    assert got["available"] == []
    assert got["error"] == ["Update refused: release v2.5.0 is not signed"]


def test_checker_refuses_a_manifest_for_another_version(checker, monkeypatch):
    manifest, sig = _signed(version="2.4.9")
    _github(monkeypatch, "v2.5.0", {"JobManager.exe": EXE, "jobmanager-manifest.json": manifest,
                                    "jobmanager-manifest.json.sig": sig})
    c, got = checker
    c.run()
    assert got["available"] == []
    assert "2.4.9" in got["error"][0]


def test_checker_refuses_an_unpinned_signer(checker, monkeypatch):
    manifest, sig = _signed(key=OTHER, kid="0123456789abcdef")
    _github(monkeypatch, "v2.5.0", {"JobManager.exe": EXE, "jobmanager-manifest.json": manifest,
                                    "jobmanager-manifest.json.sig": sig})
    c, got = checker
    c.run()
    assert got["available"] == []
    assert got["error"][0].startswith("Update refused")
