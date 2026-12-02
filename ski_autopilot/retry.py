"""Tiny retry helper with exponential backoff (sleep is injectable so tests run instantly)."""

from __future__ import annotations

import time
from typing import Callable, TypeVar

T = TypeVar("T")


def retry(
    fn: Callable[[], T],
    *,
    attempts: int = 3,
    base_delay: float = 1.0,
    is_retryable: Callable[[Exception], bool] = lambda exc: True,
    sleep: Callable[[float], None] = time.sleep,
) -> T:
    """Call ``fn`` up to ``attempts`` times; back off 1s, 2s, 4s... between tries.

    Non-retryable exceptions are re-raised immediately so that, for example, an
    expired access token fails fast instead of burning three attempts.
    """
    for attempt in range(attempts):
        try:
            return fn()
        except Exception as exc:  # noqa: BLE001 - we re-raise unless retryable
            if attempt == attempts - 1 or not is_retryable(exc):
                raise
            sleep(base_delay * (2**attempt))
    raise AssertionError("unreachable")  # pragma: no cover
