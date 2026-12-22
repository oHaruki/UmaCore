"""Fill days missing from quota_history out of uma.moe's month array."""
import logging
from datetime import date, timedelta
from typing import Optional, Set

from config.database import db
from models import Club
from models.quota_requirement import QuotaSchedule
from services.quota_calculator import QuotaCalculator

logger = logging.getLogger(__name__)


async def gap_days(club_id, data_date: date) -> Set[date]:
    """Days of the month before ``data_date`` the whole club has no data for.

    Only counts from the club's first scraped day, so a club added mid-month
    isn't given history from before it was tracked.
    """
    rows = await db.fetch(
        "SELECT DISTINCT date FROM quota_history "
        "WHERE club_id = $1 AND date >= $2 AND date < $3",
        club_id, data_date.replace(day=1), data_date,
    )
    have = {r['date'] for r in rows}
    if not have:
        return set()
    first = min(have)
    return {first + timedelta(days=n) for n in range((data_date - first).days)} - have


async def backfill_month(club: Club, scraped_data: dict, year: int, month: int,
                         only: Optional[Set[date]] = None) -> int:
    """Insert quota_history rows for scraped days that have none. Returns how many.

    ``fans[i]`` is the member's month total at the close of ``date(year, month, i)``.
    ``only`` limits it to those days. Existing rows are never changed.
    """
    schedule = await QuotaSchedule.load(club.club_id)
    month_start = date(year, month, 1)
    added = 0

    for trainer_id, member_data in scraped_data.items():
        member = await db.fetchrow(
            "SELECT member_id, join_date FROM members "
            "WHERE club_id = $1 AND trainer_id = $2 AND is_active = TRUE",
            club.club_id, trainer_id
        )
        if not member:
            continue

        fans: list = member_data['fans']
        existing = {
            row['date']: row['deficit_surplus']
            for row in await db.fetch(
                "SELECT date, deficit_surplus FROM quota_history "
                "WHERE member_id = $1 AND date >= $2",
                member['member_id'], month_start
            )
        }

        behind = 0

        # index 0 is last month's baseline, not a day of this one
        for i in range(max(1, member_data['join_day']), len(fans)):
            if fans[i] == 0:
                behind = 0
                continue

            day = date(year, month, i)
            if day in existing:
                behind = behind + 1 if existing[day] < 0 else 0
                continue
            if only is not None and (day not in only or day < member['join_date']):
                continue

            expected = await QuotaCalculator.calculate_expected_fans(
                club.club_id, member['join_date'], day, club.quota_period, schedule=schedule
            )
            diff = fans[i] - expected
            behind = behind + 1 if diff < 0 else 0

            await db.execute(
                """
                INSERT INTO quota_history
                    (member_id, club_id, date, cumulative_fans, expected_fans,
                     deficit_surplus, days_behind)
                VALUES ($1, $2, $3, $4, $5, $6, $7)
                ON CONFLICT (member_id, date) DO NOTHING
                """,
                member['member_id'], club.club_id, day, fans[i], expected, diff, behind
            )
            added += 1

    return added


async def fill_gaps(club: Club, scraped_data: dict, data_date: date) -> int:
    """Fill days earlier this month that were never scraped for this club."""
    gaps = await gap_days(club.club_id, data_date)
    if not gaps:
        return 0
    added = await backfill_month(club, scraped_data, data_date.year, data_date.month, only=gaps)
    if added:
        logger.info(f"Filled {added} rows for {club.club_name}, missed days: "
                    f"{', '.join(str(d) for d in sorted(gaps))}")
    return added
