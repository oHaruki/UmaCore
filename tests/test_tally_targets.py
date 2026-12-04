"""Tally image month targets must follow the club's quota period, like Expected does."""
import asyncio
from datetime import date

import pytest

from models.quota_requirement import QuotaSchedule
from services.quota_calculator import PERIOD_DAYS, QuotaCalculator
from services.tally_renderer import month_target

DEC_1 = date(2026, 12, 1)
DEC_31 = date(2026, 12, 31)
BEFORE = date(2026, 11, 1)


def sched(quota, pairs=()):
    return QuotaSchedule.from_pairs(pairs, quota)


@pytest.mark.parametrize("period,quota,expected", [
    ("daily", 1_500_000, 46_500_000),
    ("weekly", 700_000, round(700_000 / 7 * 31)),
    ("biweekly", 1_500_000, round(1_500_000 / 14 * 31)),
])
def test_full_month_uses_per_day_share(period, quota, expected):
    assert month_target(sched(quota), PERIOD_DAYS[period], DEC_1, DEC_31, BEFORE) == expected


def test_biweekly_need_per_day_from_report():
    # Comfy Club, Dec 3: 1.5M per 2 weeks, member at 0 fans, 29 days left
    target = month_target(sched(1_500_000), 14, DEC_1, DEC_31, BEFORE)
    assert round(target / 29) == 114_532


def test_join_day_is_free():
    s = sched(1_400_000)
    assert month_target(s, 14, DEC_1, DEC_31, date(2026, 12, 2)) == round(100_000 * 29)


def test_schedule_change_mid_month():
    s = sched(1_000_000, [(date(2026, 12, 16), 2_000_000)])
    assert month_target(s, 1, DEC_1, DEC_31, BEFORE) == 15 * 1_000_000 + 16 * 2_000_000


@pytest.mark.parametrize("period", ["daily", "weekly", "biweekly"])
@pytest.mark.parametrize("join", [BEFORE, DEC_1, date(2026, 12, 10)])
def test_matches_expected_fans_at_month_end(period, join):
    s = sched(1_500_000, [(date(2026, 12, 20), 2_100_000)])
    want = asyncio.run(QuotaCalculator.calculate_expected_fans(None, join, DEC_31, period, schedule=s))
    assert month_target(s, PERIOD_DAYS[period], DEC_1, DEC_31, join) == want
