"""
Bulk circle reads from uma.moe: many clubs' month data in one request.

Used by the scheduled work only (daily scrapes, live boards). It fetches ahead for
every club due together and hands each scraper its month in the single-club
endpoint's shape, so parsing is the same code either way.

Nothing here raises. A club the bulk call couldn't answer is simply left out, and
its scraper makes the normal request instead.
"""
from typing import Dict, Iterable, List, Optional, Set, Tuple
import logging
import time

import aiohttp

from config.settings import UMAMOE_API_KEY, UMAMOE_BULK_SIZE, UMAMOE_USER_AGENT
from utils.api_metrics import track_api_call
from utils.rate_limiter import umamoe_limiter, PRIORITY_BACKGROUND

logger = logging.getLogger(__name__)

# One circle's fetched months. None means uma.moe has no such circle.
Months = Dict[Tuple[int, int], Optional[dict]]

_BULK_URL = "https://uma.moe/api/v4/circles/bulk"
_TIMEOUT_SEC = 20

# After a failed call, leave bulk alone this long and let clubs fetch singly.
_COOLDOWN_SEC = 300
_paused_until = 0.0

# IDs are i64 on uma.moe's side, and one that doesn't fit rejects the whole request.
_MAX_ID = 2 ** 63 - 1


def _as_number(circle_id) -> Optional[int]:
    try:
        number = int(circle_id)
    except (TypeError, ValueError):
        return None
    return number if 0 < number <= _MAX_ID else None


async def prefetch(wanted: Iterable[Tuple[str, int, int]]) -> Dict[str, Months]:
    """Fetch ``(circle_id, year, month)`` triples, keyed by circle id as given."""
    if not UMAMOE_API_KEY or UMAMOE_BULK_SIZE < 2:
        return {}

    by_month: Dict[Tuple[int, int], Dict[int, Set[str]]] = {}
    for circle_id, year, month in wanted:
        number = _as_number(circle_id)
        if number is not None:
            by_month.setdefault((year, month), {}).setdefault(number, set()).add(circle_id)

    found: Dict[str, Months] = {}
    for (year, month), asked in by_month.items():
        if len(asked) < 2:
            continue                    # costs the same as the normal request
        numbers = list(asked)
        for i in range(0, len(numbers), UMAMOE_BULK_SIZE):
            answers = await _fetch(numbers[i:i + UMAMOE_BULK_SIZE], year, month)
            for number, payload in answers.items():
                for circle_id in asked[number]:
                    found.setdefault(circle_id, {})[(year, month)] = payload
    return found


async def _fetch(numbers: List[int], year: int, month: int) -> Dict[int, Optional[dict]]:
    """One bulk request. Empty on any failure."""
    global _paused_until
    if time.monotonic() < _paused_until:
        return {}

    headers = {
        "Accept-Encoding": "gzip, deflate",
        "User-Agent": UMAMOE_USER_AGENT,
        "X-API-Key": UMAMOE_API_KEY or "",
    }
    body = {"circle_ids": numbers, "include_members": True, "year": year, "month": month}
    try:
        await umamoe_limiter.acquire(PRIORITY_BACKGROUND)
        async with aiohttp.ClientSession(headers=headers) as session:
            async with track_api_call("uma.moe", "circles_bulk",
                                      context=f"{len(numbers)} clubs {year}-{month:02d}") as m:
                async with session.post(_BULK_URL, json=body,
                                        timeout=aiohttp.ClientTimeout(total=_TIMEOUT_SEC)) as resp:
                    m["status_code"] = resp.status
                    if resp.status != 200:
                        raise ValueError(f"HTTP {resp.status}: {(await resp.text())[:200]}")
                    data = await resp.json()
                    m["ok"] = True
        return _read_answers(data, numbers, year, month)
    except Exception as e:
        _paused_until = time.monotonic() + _COOLDOWN_SEC
        logger.warning(
            f"uma.moe bulk fetch of {len(numbers)} clubs failed, using single requests "
            f"for {_COOLDOWN_SEC}s: {type(e).__name__}: {e}"
        )
        return {}


def _read_answers(data: dict, numbers: List[int], year: int,
                  month: int) -> Dict[int, Optional[dict]]:
    """Map circle id to a single-endpoint payload, or None for ids uma.moe doesn't know."""
    asked = set(numbers)
    out: Dict[int, Optional[dict]] = {n: None for n in data.get("not_found") or [] if n in asked}
    for circle in data.get("circles") or []:
        number, members = circle.get("circle_id"), circle.get("members")
        if number not in asked or not isinstance(members, list):
            continue
        # These rows end up in quota history, so never accept another month's.
        if any((r.get("year", year), r.get("month", month)) != (year, month) for r in members):
            logger.error(f"circle {number}: bulk returned rows outside {year}-{month:02d}, ignoring")
            continue
        out[number] = {
            "circle": {k: v for k, v in circle.items() if k != "members"},
            "members": members,
            "club_rank": circle.get("club_rank"),
        }
    return out
