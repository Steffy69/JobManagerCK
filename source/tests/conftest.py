"""Shared pytest fixtures.

The JobManager smoke tests load the real ``~/.jobmanager/settings.json``.
If CK OPS is enabled on this machine, a real bridge would start a sync
worker and write ``ckops_*`` files. This autouse fixture makes every test
get a ``NullBridge`` from ``ckops_bridge.create_bridge``.

``test_ckops_bridge.py`` keeps a reference to the real function, taken at
import time, and passes tmp paths to it.

The label-file stability wait (``ljd_materials.STABLE_INTERVAL_S``) is set
to 0 so tests do not sleep; ``test_ljd_write_race.py`` passes its own times.
"""

from __future__ import annotations

import pytest

import ckops_bridge
import ljd_materials


@pytest.fixture(autouse=True)
def _ckops_null_bridge(monkeypatch):
    monkeypatch.setattr(
        ckops_bridge,
        "create_bridge",
        lambda *args, **kwargs: ckops_bridge.NullBridge(),
    )
    yield


@pytest.fixture(autouse=True)
def _no_label_stability_sleep(monkeypatch):
    monkeypatch.setattr(ljd_materials, "STABLE_INTERVAL_S", 0.0)
    yield
