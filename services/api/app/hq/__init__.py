"""BASHT HQ control plane (LOCAL PROTOTYPE).

Everything in this package is behind HQ_CONTROL_PLANE_ENABLED, which is OFF unless set to an explicit truthy value. With the flag
off the router is not mounted (app/main.py), every route also refuses at request time, and the HQ migration track is a separate
command (`python -m app.hq.migrate`) that nothing runs automatically. See docs/hq/HQ-CONTROL-PLANE-COORDINATION.md.
"""
from __future__ import annotations

import os

FLAG = "HQ_CONTROL_PLANE_ENABLED"
_TRUTHY = {"1", "true", "yes", "on"}


def enabled() -> bool:
    return os.environ.get(FLAG, "").strip().lower() in _TRUTHY
