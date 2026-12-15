"""Release guard (scripts/release.sh): stop when the pinned release keys are empty or malformed.

An app built with no valid key refuses every later update, so such a build must never ship.
Exit 0 = keys good, 1 = refused (reason on stderr).
"""

from __future__ import annotations

import sys

from release_keys import RELEASE_KEYS
from update_verify import UpdateRefused, parse_keys


def main(keys_doc: object = None) -> int:
    try:
        keys = parse_keys(RELEASE_KEYS if keys_doc is None else keys_doc)
    except UpdateRefused as exc:
        print(f"ERROR: source/release_keys.py: {exc}. Run the key ceremony (CK OPS spec R1) first.", file=sys.stderr)
        return 1
    print(f"Release keys OK: {len(keys)} pinned.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
