"""Shared pytest fixtures.

The JobManager smoke tests load the real ``~/.jobmanager/settings.json``.
If CK OPS is enabled on this machine, a real bridge would start a sync
worker and write ``ckops_*`` files. This autouse fixture makes every test
get a ``NullBridge`` from ``ckops_bridge.create_bridge``.

``test_ckops_bridge.py`` keeps a reference to the real function, taken at
import time, and passes tmp paths to it.
"""

from __future__ import annotations

import pytest

import ckops_bridge


@pytest.fixture(autouse=True)
def _ckops_null_bridge(monkeypatch):
    monkeypatch.setattr(
        ckops_bridge,
        "create_bridge",
        lambda *args, **kwargs: ckops_bridge.NullBridge(),
    )
    yield
