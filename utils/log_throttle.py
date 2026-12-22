"""Keep a problem that comes back every few minutes to one log line a day."""
import time
from typing import Dict, Hashable

QUIET_SEC = 24 * 3600

_last: Dict[Hashable, float] = {}


def should_log(*key: Hashable) -> bool:
    """True the first time ``key`` shows up, then again once a day."""
    now = time.monotonic()
    last = _last.get(key)
    if last is not None and now - last < QUIET_SEC:
        return False
    _last[key] = now
    return True


def reset() -> None:
    _last.clear()
