"""Numeric ``CIQSIM_*`` settings read from the environment, never fatally.

These are read at import time. A bare ``float(os.environ[...])`` turned a typo
(``CIQSIM_IDLE_EXIT_S=30m``) into a ValueError traceback from every ``ciqkit
sim`` command, and an auto-spawned broker died at import so the client could
only say it "did not start". A value that does not parse, or is out of range,
is logged and the default used instead, the way ``CIQKIT_ON_HOLD`` already
falls back to ``auto``. Stdlib-only.
"""
from __future__ import annotations

import logging
import math
import os

log = logging.getLogger(__name__)


def _fallback(name: str, raw: str, why: str, default):
    log.warning("ignoring %s=%r (%s); using %s", name, raw, why, default)
    return default


def env_float(name: str, default: float, *, minimum: float = 0.0) -> float:
    """``float(os.environ[name])``, or ``default`` when unset, malformed,
    not finite or below ``minimum``."""
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    try:
        v = float(raw)
    except ValueError:
        return _fallback(name, raw, "not a number", default)
    if not math.isfinite(v) or v < minimum:
        return _fallback(name, raw, f"must be a finite number >= {minimum:g}", default)
    return v


def env_int(name: str, default: int, *, minimum: int = 0) -> int:
    """``int(os.environ[name])``, or ``default`` when unset, malformed or
    below ``minimum``."""
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    try:
        v = int(raw)
    except ValueError:
        return _fallback(name, raw, "not an integer", default)
    if v < minimum:
        return _fallback(name, raw, f"must be an integer >= {minimum}", default)
    return v
