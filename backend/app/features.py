"""Route guard for the FEATURES switch (see app/config.py)."""

from __future__ import annotations

from collections.abc import Callable

from fastapi import HTTPException

from .config import FEATURE_NAMES, get_settings


def require_feature(name: str) -> Callable[[], None]:
    """FastAPI dependency: 404 unless feature `name` is switched on.

    Checked per request (not at import time) so the setting can be flipped in
    tests without rebuilding the app.
    """
    if name not in FEATURE_NAMES:
        raise ValueError(f"unknown feature {name!r}")

    def guard() -> None:
        if not get_settings().feature_enabled(name):
            raise HTTPException(404, "Not Found")

    return guard
