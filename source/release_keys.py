"""Pinned Ed25519 release keys (public). Same content as CK OPS deploy/signing/release_keys.json.

Empty until the key ceremony: with no key, every update is refused (fail closed).
"""

RELEASE_KEYS: dict = {"format": 1, "keys": [{"key_id": "d09e4299370d0d5c", "public_key": "PNkMkwzY4HRNt5ozZ7LBCvIehw7rsIqO8NJTGCUMejg=", "role": "primary"}, {"key_id": "ecc66914d2f3b372", "public_key": "O1FmJSmf/hSXeHyfm729aZ3TScPiD9dx3e9aoeUZwlg=", "role": "backup"}]}
