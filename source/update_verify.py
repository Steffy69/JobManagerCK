"""Check a signed JobManagerCK release (Ed25519). Same rules as CK OPS deploy/ck-server/verify_release.py.

Manifest: JSON bytes, signed as they are.
Signature: {"format": 1, "key_id": "<16 hex>", "sig": "<base64, 64 bytes>"}.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import json
import re

FORMAT = 1
PRODUCT = "jobmanagerck"
VERSION_RE = re.compile(r"^\d{1,4}\.\d{1,4}\.\d{1,4}$")
SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
KEY_ID_RE = re.compile(r"^[0-9a-f]{16}$")
MAX_META_BYTES = 64 * 1024
MAX_EXE_BYTES = 400 * 1024 * 1024
ROLES = frozenset({"primary", "backup"})


class UpdateRefused(Exception):
    """The release is not signed by a pinned key or does not match its manifest."""


def key_id_for(raw_public_key: bytes) -> str:
    return hashlib.sha256(raw_public_key).hexdigest()[:16]


def _b64(value: object, length: int, what: str) -> bytes:
    if not isinstance(value, str):
        raise UpdateRefused(f"{what} is not text")
    try:
        raw = base64.b64decode(value, validate=True)
    except (binascii.Error, ValueError):
        raise UpdateRefused(f"{what} is not valid base64") from None
    if len(raw) != length:
        raise UpdateRefused(f"{what} has the wrong length")
    return raw


def parse_keys(doc: object) -> dict[str, bytes]:
    if not isinstance(doc, dict) or doc.get("format") != FORMAT or not isinstance(doc.get("keys"), list):
        raise UpdateRefused("keys have the wrong format")
    keys: dict[str, bytes] = {}
    for entry in doc["keys"]:
        if not isinstance(entry, dict) or entry.get("role") not in ROLES:
            raise UpdateRefused("key entry is not valid")
        raw = _b64(entry.get("public_key"), 32, "public key")
        if entry.get("key_id") != key_id_for(raw):
            raise UpdateRefused("key entry has a wrong key_id")
        keys[entry["key_id"]] = raw
    if not keys:
        raise UpdateRefused("no release key is pinned")
    return keys


def _json(data: bytes, what: str) -> object:
    try:
        return json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        raise UpdateRefused(f"{what} is not valid JSON") from None


def verify_manifest(manifest_bytes: bytes, sig_bytes: bytes, keys_doc: object, expected_file: str) -> dict:
    """Signature first, then the fields. Returns the manifest."""
    from cryptography.exceptions import InvalidSignature
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

    keys = parse_keys(keys_doc)
    if len(manifest_bytes) > MAX_META_BYTES or len(sig_bytes) > MAX_META_BYTES:
        raise UpdateRefused("manifest or signature is too large")
    sig_doc = _json(sig_bytes, "signature")
    if not isinstance(sig_doc, dict) or sig_doc.get("format") != FORMAT:
        raise UpdateRefused("signature has the wrong format")
    kid = sig_doc.get("key_id")
    if not isinstance(kid, str) or not KEY_ID_RE.match(kid) or kid not in keys:
        raise UpdateRefused("signature key is not pinned")
    signature = _b64(sig_doc.get("sig"), 64, "signature")
    try:
        Ed25519PublicKey.from_public_bytes(keys[kid]).verify(signature, manifest_bytes)
    except InvalidSignature:
        raise UpdateRefused("signature does not match") from None
    m = _json(manifest_bytes, "manifest")
    if not isinstance(m, dict) or m.get("format") != FORMAT:
        raise UpdateRefused("manifest format is not supported")
    if m.get("product") != PRODUCT:
        raise UpdateRefused("manifest is for another product")
    if not isinstance(m.get("version"), str) or not VERSION_RE.match(m["version"]):
        raise UpdateRefused("manifest version is not x.y.z")
    if m.get("file") != expected_file:
        raise UpdateRefused("manifest file name does not match")
    size = m.get("size")
    if isinstance(size, bool) or not isinstance(size, int) or not 0 < size <= MAX_EXE_BYTES:
        raise UpdateRefused("manifest size is not allowed")
    if not isinstance(m.get("sha256"), str) or not SHA256_RE.match(m["sha256"]):
        raise UpdateRefused("manifest sha256 is not valid")
    return m
