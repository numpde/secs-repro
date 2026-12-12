"""Validate relative durations before passing them to native wait APIs."""

import math
from threading import TIMEOUT_MAX

from provider_core.type_requirements import require_type


def _require_seconds(seconds: object, *, allow_zero: bool) -> int | float:
    require_type(seconds, (int, float))

    if (type(seconds) is float) and not math.isfinite(seconds):
        raise ValueError(f"{seconds=} should be finite")

    if allow_zero:
        if not (0 <= seconds):
            raise ValueError(f"{seconds=} should be nonnegative")
    elif not (0 < seconds):
        raise ValueError(f"{seconds=} should be positive")

    if seconds > TIMEOUT_MAX:
        raise ValueError(f"{seconds=} should not exceed native {TIMEOUT_MAX=}")

    return seconds


def require_positive_seconds(seconds: object) -> int | float:
    """Return positive finite seconds representable by native wait APIs."""

    return _require_seconds(seconds, allow_zero=False)


def require_nonnegative_seconds(seconds: object) -> int | float:
    """Return nonnegative finite seconds representable by native wait APIs."""

    return _require_seconds(seconds, allow_zero=True)
