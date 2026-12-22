"""End-to-end write-path tests against a real Postgres.

Skipped unless ``SELFTEST_ADMIN_URL`` is set — it points at a database whose role
may ``CREATE DATABASE``. Each run creates a throwaway database, builds the schema
from scratch (so the migration path in ``initialize_schema`` is exercised as on a
fresh install), drives a simulated month through the full pipeline, then drops it.
Nothing outside the throwaway database is touched.

    SELFTEST_ADMIN_URL="postgresql://user:pw@host/neondb" python -m pytest \
        tests/test_db_write_path.py -v

Covers what the fake-API simulation cannot: quota_history writes, the month
rollover, bomb lifecycle, and idempotency under repeated scrapes.
"""
import asyncio
import os
import re
import uuid
from datetime import date, datetime, timedelta, timezone

import pytest

ADMIN_URL = os.getenv("SELFTEST_ADMIN_URL")
pytestmark = pytest.mark.skipif(
    not ADMIN_URL, reason="set SELFTEST_ADMIN_URL to run write-path tests")

UTC = timezone.utc


def _clean(url: str) -> str:
    """asyncpg rejects sslmode / channel_binding in the query string."""
    out = re.sub(r"[?&](sslmode|channel_binding)=[^&]*", "", url)
    return out


def _swap_db(url: str, dbname: str) -> str:
    base = _clean(url).rsplit("/", 1)[0]
    return f"{base}/{dbname}"


# --------------------------------------------------------------------------- #
# throwaway database
# --------------------------------------------------------------------------- #

@pytest.fixture(scope="module")
def test_db_url():
    import asyncpg
    name = f"umacore_selftest_{uuid.uuid4().hex[:8]}"

    async def create():
        conn = await asyncpg.connect(_clean(ADMIN_URL), ssl="require", timeout=30)
        try:
            await conn.execute(f'CREATE DATABASE "{name}"')
        finally:
            await conn.close()

    async def drop():
        conn = await asyncpg.connect(_clean(ADMIN_URL), ssl="require", timeout=30)
        try:
            await conn.execute(
                "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
                "WHERE datname = $1 AND pid <> pg_backend_pid()", name)
            await conn.execute(f'DROP DATABASE IF EXISTS "{name}"')
        finally:
            await conn.close()

    asyncio.run(create())
    try:
        yield _swap_db(ADMIN_URL, name)
    finally:
        asyncio.run(drop())


@pytest.fixture(scope="module")
def prepared_db(test_db_url):
    """Build the schema once, in its own event loop."""
    async def setup():
        from config.database import db
        db.url = test_db_url
        await db.connect()
        await db.initialize_schema()
        await db.disconnect()

    asyncio.run(setup())
    return test_db_url


def run_db(url, coro_fn):
    """Run one async test body against a clean database.

    Everything happens inside a single ``asyncio.run`` because an asyncpg pool is
    bound to the loop that created it — connecting in one loop and querying in
    another is what "Event loop is closed" means here.
    """
    async def wrapper():
        from config.database import db
        db.url = url
        await db.connect()
        try:
            await db.execute(
                "TRUNCATE clubs, members, quota_history, bombs, "
                "quota_requirements, club_rank_history CASCADE")
            return await coro_fn(db)
        finally:
            await db.disconnect()

    return asyncio.run(wrapper())


async def _make_club(name="SimClub", circle_id="452414222", **kw):
    from models import Club
    from datetime import time as dtime
    return await Club.create(
        club_name=name, scrape_url="https://example.invalid",
        circle_id=circle_id, guild_id=1,
        daily_quota=kw.get("daily_quota", 5_000_000),
        quota_period=kw.get("quota_period", "daily"),
        timezone="UTC", scrape_time=kw.get("scrape_time", dtime(17, 0)),
        bomb_trigger_days=kw.get("bomb_trigger_days", 3),
        bomb_countdown_days=kw.get("bomb_countdown_days", 7),
    )


# --------------------------------------------------------------------------- #
# schema
# --------------------------------------------------------------------------- #

class TestSchemaBuildsClean:
    def test_all_expected_tables_exist(self, prepared_db):
        async def go(db):
            rows = await db.fetch(
                "SELECT tablename FROM pg_tables WHERE schemaname='public'")
            return {r["tablename"] for r in rows}
        tables = run_db(prepared_db, go)
        for t in ("clubs", "members", "quota_history", "bombs",
                  "quota_requirements", "club_rank_history", "api_usage"):
            assert t in tables, f"{t} missing after initialize_schema()"

    def test_migrated_columns_present_on_fresh_install(self, prepared_db):
        """The guarded ALTERs must apply on an empty database, not just an old one."""
        async def go(db):
            rows = await db.fetch(
                "SELECT column_name FROM information_schema.columns "
                "WHERE table_name='clubs'")
            return {r["column_name"] for r in rows}
        cols = run_db(prepared_db, go)
        for c in ("circle_id", "guild_id", "bombs_enabled", "quota_period",
                  "public_slug", "image_report_enabled",
                  "monthly_info_channel_id", "monthly_info_message_id",
                  "period_anchor_date", "report_daily_gain"):
            assert c in cols, f"clubs.{c} missing on a fresh install"

    def test_idempotent(self, prepared_db):
        """Running it twice must not fail."""
        run_db(prepared_db, lambda db: db.initialize_schema())


# --------------------------------------------------------------------------- #
# month rollover — the logic that replaced the destructive heuristic
# --------------------------------------------------------------------------- #

class TestMonthRollover:
    def test_does_not_fire_mid_month(self, prepared_db):
        async def go(db):
            from services.quota_calculator import QuotaCalculator
            club = await _make_club()
            qc = QuotaCalculator()
            await qc.process_scraped_data(
                club.club_id,
                {"1": {"name": "A", "trainer_id": "1", "fans": [0, 1_000_000], "join_day": 1}},
                date(2026, 7, 10), 2)
            return await qc.handle_month_rollover(club.club_id, date(2026, 7, 11))
        assert run_db(prepared_db, go) is False

    def test_fires_on_month_change(self, prepared_db):
        async def go(db):
            from services.quota_calculator import QuotaCalculator
            club = await _make_club()
            qc = QuotaCalculator()
            await qc.process_scraped_data(
                club.club_id,
                {"1": {"name": "A", "trainer_id": "1", "fans": [0, 1_000_000], "join_day": 1}},
                date(2026, 7, 30), 2)
            return await qc.handle_month_rollover(club.club_id, date(2026, 8, 2))
        assert run_db(prepared_db, go) is True

    def test_preserves_quota_history(self, prepared_db):
        """The old heuristic DELETEd it. It must survive a rollover."""
        async def go(db):
            from services.quota_calculator import QuotaCalculator
            club = await _make_club()
            qc = QuotaCalculator()
            for day, fans in ((10, 3_000_000), (11, 6_000_000)):
                await qc.process_scraped_data(
                    club.club_id,
                    {"1": {"name": "A", "trainer_id": "1",
                           "fans": [0] * (day - 1) + [fans], "join_day": 1}},
                    date(2026, 7, day), day)
            before = await db.fetchval(
                "SELECT count(*) FROM quota_history WHERE club_id=$1", club.club_id)
            await qc.handle_month_rollover(club.club_id, date(2026, 8, 2))
            after = await db.fetchval(
                "SELECT count(*) FROM quota_history WHERE club_id=$1", club.club_id)
            return before, after
        before, after = run_db(prepared_db, go)
        assert before > 0
        assert after == before, "quota_history was destroyed by the rollover"

    def test_preserves_quota_requirements(self, prepared_db):
        """The old delete silently wiped admins' configured quota schedules."""
        async def go(db):
            from services.quota_calculator import QuotaCalculator
            from models import QuotaRequirement
            club = await _make_club()
            qc = QuotaCalculator()
            await QuotaRequirement.create(club.club_id, date(2026, 7, 5),
                                          9_000_000, set_by="admin")
            await qc.process_scraped_data(
                club.club_id,
                {"1": {"name": "A", "trainer_id": "1", "fans": [0, 1_000_000], "join_day": 1}},
                date(2026, 7, 30), 2)
            await qc.handle_month_rollover(club.club_id, date(2026, 8, 2))
            surviving = await db.fetchval(
                "SELECT count(*) FROM quota_requirements WHERE club_id=$1", club.club_id)
            still_applies = await QuotaRequirement.get_quota_for_date(
                club.club_id, date(2026, 8, 5))
            return surviving, still_applies
        surviving, still_applies = run_db(prepared_db, go)
        assert surviving == 1, "quota requirement was deleted by the rollover"
        assert still_applies == 9_000_000, "configured quota stopped applying"

    def test_expires_previous_month_bombs_but_keeps_history(self, prepared_db):
        async def go(db):
            from services.quota_calculator import QuotaCalculator
            from models import Bomb, Member
            club = await _make_club()
            qc = QuotaCalculator()
            await qc.process_scraped_data(
                club.club_id,
                {"1": {"name": "A", "trainer_id": "1", "fans": [0, 1_000_000], "join_day": 1}},
                date(2026, 7, 30), 2)
            member = (await Member.get_all_active(club.club_id))[0]
            await Bomb.create(member_id=member.member_id, club_id=club.club_id,
                              activation_date=date(2026, 7, 20), days_remaining=7)
            active_before = len(await Bomb.get_all_active(club.club_id))
            await qc.handle_month_rollover(club.club_id, date(2026, 8, 2))
            active_after = len(await Bomb.get_all_active(club.club_id))
            rows = await db.fetchval(
                "SELECT count(*) FROM bombs WHERE club_id=$1", club.club_id)
            return active_before, active_after, rows
        before, after, rows = run_db(prepared_db, go)
        assert before == 1
        assert after == 0, "last month's bomb still active in the new month"
        assert rows == 1, "bomb row was deleted instead of deactivated"

    def test_resets_manual_deactivation(self, prepared_db):
        async def go(db):
            from services.quota_calculator import QuotaCalculator
            club = await _make_club()
            qc = QuotaCalculator()
            await qc.process_scraped_data(
                club.club_id,
                {"1": {"name": "A", "trainer_id": "1", "fans": [0, 1_000_000], "join_day": 1}},
                date(2026, 7, 30), 2)
            await db.execute(
                "UPDATE members SET manually_deactivated = TRUE WHERE club_id=$1",
                club.club_id)
            await qc.handle_month_rollover(club.club_id, date(2026, 8, 2))
            return await db.fetchval(
                "SELECT count(*) FROM members WHERE club_id=$1 AND manually_deactivated",
                club.club_id)
        assert run_db(prepared_db, go) == 0

    def test_transferred_member_does_not_wipe_the_month(self, prepared_db):
        """The exact scenario the old >50%-drop heuristic mis-fired on."""
        async def go(db):
            from services.quota_calculator import QuotaCalculator
            club = await _make_club()
            qc = QuotaCalculator()
            # An established member builds history.
            for day in (10, 11, 12):
                await qc.process_scraped_data(
                    club.club_id,
                    {"1": {"name": "Veteran", "trainer_id": "1",
                           "fans": [0] * (day - 1) + [day * 10_000_000], "join_day": 1}},
                    date(2026, 7, day), day)
            before = await db.fetchval(
                "SELECT count(*) FROM quota_history WHERE club_id=$1", club.club_id)
            # Now a transfer joins showing a far smaller monthly figure — a >50%
            # drop versus the stored total.
            await qc.process_scraped_data(
                club.club_id,
                {"1": {"name": "Veteran", "trainer_id": "1",
                       "fans": [0] * 12 + [130_000_000], "join_day": 1},
                 "2": {"name": "Transfer", "trainer_id": "2",
                       "fans": [0] * 12 + [500_000], "join_day": 13}},
                date(2026, 7, 13), 13)
            after = await db.fetchval(
                "SELECT count(*) FROM quota_history WHERE club_id=$1", club.club_id)
            return before, after
        before, after = run_db(prepared_db, go)
        assert after > before, "history shrank — a reset was wrongly triggered"


# --------------------------------------------------------------------------- #
# full pipeline across a month boundary
# --------------------------------------------------------------------------- #

class TestFullMonthPipeline:
    def test_month_of_scrapes_produces_contiguous_history(self, prepared_db):
        """Drive the real scraper + real DB writes across the Jul->Aug boundary."""
        async def go(db):
            from services.quota_calculator import QuotaCalculator
            from tests.fake_umamoe import FakeUmaMoe, default_roster
            from tests.test_month_simulation import make_scraper

            club = await _make_club(daily_quota=2_000_000)
            qc = QuotaCalculator()
            backend = FakeUmaMoe(members=default_roster())

            written = []
            d = date(2026, 7, 20)
            while d <= date(2026, 8, 5):
                now = datetime(d.year, d.month, d.day, 17, tzinfo=UTC)
                scraper = make_scraper(backend, now)
                parsed = await scraper.scrape()
                data_date = scraper.get_data_date()
                await qc.process_scraped_data(
                    club.club_id, parsed, data_date, scraper.get_current_day())
                written.append(data_date)
                d += timedelta(days=1)

            rows = await db.fetch(
                "SELECT date, count(*) n, sum(cumulative_fans) total "
                "FROM quota_history WHERE club_id=$1 GROUP BY date ORDER BY date",
                club.club_id)
            return written, [(r["date"], r["n"], r["total"]) for r in rows]

        written, rows = run_db(prepared_db, go)
        dates = [r[0] for r in rows]

        assert dates == sorted(set(written)), "stored dates differ from reported ones"
        # Within a month, stored dates must be contiguous.
        for month in (7, 8):
            mdays = [d.day for d in dates if d.month == month]
            assert mdays == list(range(min(mdays), max(mdays) + 1)), \
                f"gap in month {month}: {mdays}"
        # Nobody may be recorded with zero fans club-wide on any day.
        for d, n, total in rows:
            assert total and total > 0, f"{d}: club total {total}"

    def test_repeated_scrape_is_idempotent(self, prepared_db):
        """The month-boundary repeat rewrites a row with identical values."""
        async def go(db):
            from services.quota_calculator import QuotaCalculator
            from tests.fake_umamoe import FakeUmaMoe, default_roster
            from tests.test_month_simulation import make_scraper

            club = await _make_club()
            qc = QuotaCalculator()
            backend = FakeUmaMoe(members=default_roster())
            now = datetime(2026, 7, 25, 17, tzinfo=UTC)

            snapshots = []
            for _ in range(3):
                scraper = make_scraper(backend, now)
                parsed = await scraper.scrape()
                await qc.process_scraped_data(
                    club.club_id, parsed, scraper.get_data_date(),
                    scraper.get_current_day())
                rows = await db.fetch(
                    "SELECT member_id, date, cumulative_fans, expected_fans, "
                    "deficit_surplus, days_behind FROM quota_history "
                    "WHERE club_id=$1 ORDER BY member_id, date", club.club_id)
                snapshots.append([tuple(r) for r in rows])
            return snapshots

        snaps = run_db(prepared_db, go)
        assert snaps[0] == snaps[1] == snaps[2], "repeat scrape changed stored state"
        assert snaps[0], "nothing was written"


# --------------------------------------------------------------------------- #
# bomb lifecycle
# --------------------------------------------------------------------------- #

class TestJoinDayIsFree:
    """A member's join day carries no quota — they arrive at +0, never behind.

    The daily scrape always did this. The backfill path in api_server had its own
    expected-fans loop that did NOT skip the join day, so backfilled rows charged
    joiners an extra day and showed them behind on arrival. Both now go through
    QuotaCalculator so they cannot drift apart again.
    """

    def test_daily_scrape_charges_nothing_on_the_join_day(self, prepared_db):
        async def go(db):
            from services.quota_calculator import QuotaCalculator
            club = await _make_club(daily_quota=1_000_000)
            qc = QuotaCalculator()
            # Joined on day 10, reported the same day with 0 fans earned.
            await qc.process_scraped_data(
                club.club_id,
                {"1": {"name": "NewJoiner", "trainer_id": "1",
                       "fans": [0] * 9 + [0], "join_day": 10}},
                date(2026, 7, 10), 10)
            return await db.fetchrow(
                "SELECT expected_fans, deficit_surplus FROM quota_history "
                "WHERE club_id=$1", club.club_id)

        row = run_db(prepared_db, go)
        assert row is not None, "no history written for the new joiner"
        assert row["expected_fans"] == 0, "joiner was charged quota on their join day"
        assert row["deficit_surplus"] == 0, "joiner started out behind"

    def test_backfill_matches_the_daily_scrape(self, prepared_db):
        """The two paths must produce identical expected_fans for the same member."""
        async def go(db):
            from services.quota_calculator import QuotaCalculator
            from models.quota_requirement import QuotaSchedule
            club = await _make_club(daily_quota=1_000_000)
            schedule = await QuotaSchedule.load(club.club_id)

            joined = date(2026, 7, 10)
            results = {}
            for day in (10, 11, 15):
                results[day] = await QuotaCalculator.calculate_expected_fans(
                    club.club_id, joined, date(2026, 7, day), 'daily', schedule=schedule)
            return results

        r = run_db(prepared_db, go)
        assert r[10] == 0, "join day should be free"
        assert r[11] == 1_000_000, "one full day after joining"
        assert r[15] == 5_000_000, "five days after joining"

    def test_rejoining_member_restarts_at_zero(self, prepared_db):
        """A reactivated member's join_date is reset, so they get a fresh +0 day."""
        async def go(db):
            from services.quota_calculator import QuotaCalculator
            from models import Member
            club = await _make_club(daily_quota=1_000_000)
            qc = QuotaCalculator()

            payload = {"1": {"name": "Returner", "trainer_id": "1",
                             "fans": [0] * 4 + [5_000_000], "join_day": 1}}
            await qc.process_scraped_data(club.club_id, payload, date(2026, 7, 5), 5)

            member = (await Member.get_all_active(club.club_id))[0]
            await member.deactivate() if hasattr(member, "deactivate") else None
            await db.execute(
                "UPDATE members SET is_active = FALSE WHERE member_id = $1",
                member.member_id)

            # They come back on day 20 — reactivation resets join_date to that day.
            await qc.process_scraped_data(
                club.club_id,
                {"1": {"name": "Returner", "trainer_id": "1",
                       "fans": [0] * 19 + [5_000_000], "join_day": 20}},
                date(2026, 7, 20), 20)

            return await db.fetchrow(
                "SELECT join_date FROM members WHERE member_id = $1", member.member_id)

        row = run_db(prepared_db, go)
        assert row["join_date"] == date(2026, 7, 20), \
            "returning member's join_date was not reset, so they inherit old quota debt"


class TestRecalculateRepairs:
    """/recalculate must repair wrong stored fan counts, not recompute from them.

    Every row written before the JST slot fix holds an in-progress day's total
    rather than a finished one. Recomputing deficits from those values would
    faithfully reproduce the wrong answer, so the repair has to overwrite
    cumulative_fans from uma.moe's month array.
    """

    def _patched(self, monkeypatch, backend, now):
        """Point the recalculator's scraper at the fake API."""
        from tests.test_month_simulation import make_scraper
        from services import recalculator

        class Stub:
            def __init__(self, circle_id, **kw):
                self._s = make_scraper(backend, now)
            async def scrape(self):
                return await self._s.scrape()
            def get_fetched_period(self):
                return self._s.get_fetched_period()
            def get_data_date(self):
                return self._s.get_data_date()

        monkeypatch.setattr(recalculator, "UmaMoeAPIScraper", Stub)

    def test_overwrites_wrong_fan_counts(self, prepared_db, monkeypatch):
        async def go(db):
            from datetime import datetime, timezone as tz
            from services.quota_calculator import QuotaCalculator
            from services.recalculator import recalculate_club
            from tests.fake_umamoe import FakeUmaMoe, default_roster
            from tests.test_month_simulation import make_scraper

            backend = FakeUmaMoe(members=default_roster())
            now = datetime(2026, 7, 20, 17, tzinfo=tz.utc)
            self._patched(monkeypatch, backend, now)

            club = await _make_club(daily_quota=2_000_000)
            qc = QuotaCalculator()
            scraper = make_scraper(backend, now)
            parsed = await scraper.scrape()
            await qc.process_scraped_data(
                club.club_id, parsed, scraper.get_data_date(), scraper.get_current_day())

            # Corrupt every stored fan count, as the old buggy code effectively did.
            await db.execute(
                "UPDATE quota_history SET cumulative_fans = cumulative_fans + 99999999 "
                "WHERE club_id = $1", club.club_id)
            # Compare the maximum rather than the sum: the repair also backfills
            # the rest of the month, so the row count (and total) legitimately grows.
            corrupted = await db.fetchval(
                "SELECT max(cumulative_fans) FROM quota_history WHERE club_id=$1",
                club.club_id)

            result = await recalculate_club(club, date(2026, 7, 20))
            repaired = await db.fetchval(
                "SELECT max(cumulative_fans) FROM quota_history WHERE club_id=$1",
                club.club_id)
            return result, corrupted, repaired

        result, corrupted, repaired = run_db(prepared_db, go)
        assert result.fans_corrected > 0, "recalculate did not detect the wrong values"
        assert repaired == corrupted - 99_999_999, (
            f"wrong fan counts were not overwritten: {corrupted:,} -> {repaired:,}"
        )

    def test_reports_nothing_to_fix_when_data_is_already_right(self, prepared_db, monkeypatch):
        async def go(db):
            from datetime import datetime, timezone as tz
            from services.quota_calculator import QuotaCalculator
            from services.recalculator import recalculate_club
            from tests.fake_umamoe import FakeUmaMoe, default_roster
            from tests.test_month_simulation import make_scraper

            backend = FakeUmaMoe(members=default_roster())
            now = datetime(2026, 7, 20, 17, tzinfo=tz.utc)
            self._patched(monkeypatch, backend, now)

            club = await _make_club(daily_quota=2_000_000)
            scraper = make_scraper(backend, now)
            parsed = await scraper.scrape()
            await QuotaCalculator().process_scraped_data(
                club.club_id, parsed, scraper.get_data_date(), scraper.get_current_day())

            await recalculate_club(club, date(2026, 7, 20))   # first pass fills gaps
            second = await recalculate_club(club, date(2026, 7, 20))
            return second

        result = run_db(prepared_db, go)
        assert result.fans_corrected == 0, "reported corrections on already-correct data"
        assert result.rows_added == 0
        assert not result.repaired_anything

    def test_fills_in_missing_days(self, prepared_db, monkeypatch):
        async def go(db):
            from datetime import datetime, timezone as tz
            from services.quota_calculator import QuotaCalculator
            from services.recalculator import recalculate_club
            from tests.fake_umamoe import FakeUmaMoe, default_roster
            from tests.test_month_simulation import make_scraper

            backend = FakeUmaMoe(members=default_roster())
            now = datetime(2026, 7, 20, 17, tzinfo=tz.utc)
            self._patched(monkeypatch, backend, now)

            club = await _make_club(daily_quota=2_000_000)
            scraper = make_scraper(backend, now)
            parsed = await scraper.scrape()
            await QuotaCalculator().process_scraped_data(
                club.club_id, parsed, scraper.get_data_date(), scraper.get_current_day())

            before = await db.fetchval(
                "SELECT count(*) FROM quota_history WHERE club_id=$1", club.club_id)
            result = await recalculate_club(club, date(2026, 7, 20))
            after = await db.fetchval(
                "SELECT count(*) FROM quota_history WHERE club_id=$1", club.club_id)
            return result, before, after

        result, before, after = run_db(prepared_db, go)
        assert result.rows_added > 0, "a normal scrape stores one day; recalculate " \
                                      "should backfill the rest of the month"
        assert after > before

    def test_corrects_a_wrong_join_date(self, prepared_db, monkeypatch):
        async def go(db):
            from datetime import datetime, timezone as tz
            from services.quota_calculator import QuotaCalculator
            from services.recalculator import recalculate_club
            from tests.fake_umamoe import FakeUmaMoe, default_roster
            from tests.test_month_simulation import make_scraper

            backend = FakeUmaMoe(members=default_roster())
            now = datetime(2026, 7, 20, 17, tzinfo=tz.utc)
            self._patched(monkeypatch, backend, now)

            club = await _make_club(daily_quota=2_000_000)
            scraper = make_scraper(backend, now)
            parsed = await scraper.scrape()
            await QuotaCalculator().process_scraped_data(
                club.club_id, parsed, scraper.get_data_date(), scraper.get_current_day())

            await db.execute(
                "UPDATE members SET join_date = $2 WHERE club_id = $1",
                club.club_id, date(2026, 7, 1))
            result = await recalculate_club(club, date(2026, 7, 20))
            return result

        assert run_db(prepared_db, go).join_dates_fixed > 0

    def test_unstamps_a_continuing_member_stamped_with_the_first(self, prepared_db,
                                                                 monkeypatch):
        """Recalculate must undo the month-start stamp, not re-apply it.

        'Steady' has been in the circle since June, so nothing in July is their
        join day. Recalculate used to overwrite every join date from the detected
        day, and because an established member reported day 1 it stamped the whole
        club with the 1st — which handed each of them the join-day quota exemption
        they had not earned, one full day light for the rest of the month. Worse,
        the stamp was self-confirming: a second run re-detected day 1, saw the
        stored date already matched, and reported nothing to fix.
        """
        async def go(db):
            from datetime import datetime, timezone as tz
            from services.quota_calculator import QuotaCalculator
            from services.recalculator import recalculate_club
            from tests.fake_umamoe import FakeUmaMoe, default_roster
            from tests.test_month_simulation import make_scraper

            backend = FakeUmaMoe(members=default_roster())
            now = datetime(2026, 7, 20, 17, tzinfo=tz.utc)
            self._patched(monkeypatch, backend, now)

            club = await _make_club(daily_quota=2_000_000)
            scraper = make_scraper(backend, now)
            parsed = await scraper.scrape()
            await QuotaCalculator().process_scraped_data(
                club.club_id, parsed, scraper.get_data_date(), scraper.get_current_day())

            # Reproduce the damage exactly as the old code left it.
            await db.execute(
                "UPDATE members SET join_date = $2 WHERE club_id = $1 AND trainer_id = $3",
                club.club_id, date(2026, 7, 1), "1001")

            result = await recalculate_club(club, date(2026, 7, 20))
            join_date = await db.fetchval(
                "SELECT join_date FROM members WHERE club_id = $1 AND trainer_id = $2",
                club.club_id, "1001")
            expected = await db.fetchval(
                "SELECT qh.expected_fans FROM quota_history qh JOIN members m "
                "ON m.member_id = qh.member_id WHERE m.trainer_id = $1 AND qh.date = $2",
                "1001", date(2026, 7, 19))
            return result, join_date, expected

        result, join_date, expected = run_db(prepared_db, go)
        assert result.join_dates_fixed > 0, "the bad stamp was left in place"
        assert join_date < date(2026, 7, 1),             f"join_date {join_date} still claims they joined during July"
        # July 1..19 inclusive, every day charged, nothing waived.
        assert expected == 19 * 2_000_000,             f"expected_fans {expected:,} is not 19 full days"

    def test_leaves_a_correct_join_date_alone(self, prepared_db, monkeypatch):
        """The other half of "only move a join date on evidence".

        'LateJoin' really did join on July competition day 8, so that date is
        right and a repair pass must not drag it anywhere.
        """
        async def go(db):
            from datetime import datetime, timezone as tz
            from services.quota_calculator import QuotaCalculator
            from services.recalculator import recalculate_club
            from tests.fake_umamoe import FakeUmaMoe, default_roster
            from tests.test_month_simulation import make_scraper

            backend = FakeUmaMoe(members=default_roster())
            now = datetime(2026, 7, 20, 17, tzinfo=tz.utc)
            self._patched(monkeypatch, backend, now)

            club = await _make_club(daily_quota=2_000_000)
            scraper = make_scraper(backend, now)
            parsed = await scraper.scrape()
            await QuotaCalculator().process_scraped_data(
                club.club_id, parsed, scraper.get_data_date(), scraper.get_current_day())

            await recalculate_club(club, date(2026, 7, 20))
            return await db.fetchval(
                "SELECT join_date FROM members WHERE club_id = $1 AND trainer_id = $2",
                club.club_id, "1004")

        assert run_db(prepared_db, go) == date(2026, 7, 8)

    def test_survives_uma_moe_being_unreachable(self, prepared_db, monkeypatch):
        """Must still recompute deficits and bombs, and say it was partial."""
        async def go(db):
            from services import recalculator
            from services.quota_calculator import QuotaCalculator
            from services.recalculator import recalculate_club

            class Dead:
                def __init__(self, *a, **kw): pass
                async def scrape(self): raise ConnectionError("uma.moe down")
            monkeypatch.setattr(recalculator, "UmaMoeAPIScraper", Dead)

            club = await _make_club(daily_quota=1_000_000)
            await QuotaCalculator().process_scraped_data(
                club.club_id,
                {"1": {"name": "A", "trainer_id": "1",
                       "fans": [0] * 9 + [3_000_000], "join_day": 1}},
                date(2026, 7, 10), 10)
            return await recalculate_club(club, date(2026, 7, 10))

        result = run_db(prepared_db, go)
        assert result.warnings, "a failed fetch must be reported, not silently ignored"
        assert result.rows_written > 0, "derived values should still be recomputed"


class TestScrapeTimestamp:
    """The web club page reads MAX(created_at) as "when did the scrape last run".

    A new month's day 1 is deferred, so the 1st rewrites the previous month's
    final row rather than inserting a new date. If the upsert left created_at
    alone, every club would look days stale at the start of each month.
    """

    def test_rewriting_an_existing_date_refreshes_created_at(self, prepared_db):
        async def go(db):
            from services.quota_calculator import QuotaCalculator
            club = await _make_club()
            qc = QuotaCalculator()
            payload = {"1": {"name": "A", "trainer_id": "1",
                             "fans": [0, 1_000_000], "join_day": 1}}

            await qc.process_scraped_data(club.club_id, payload, date(2026, 7, 30), 2)
            first = await db.fetchval(
                "SELECT MAX(created_at) FROM quota_history WHERE club_id=$1", club.club_id)

            # Same date again — the month-boundary repeat.
            await db.execute(
                "UPDATE quota_history SET created_at = created_at - interval '2 days' "
                "WHERE club_id = $1", club.club_id)
            aged = await db.fetchval(
                "SELECT MAX(created_at) FROM quota_history WHERE club_id=$1", club.club_id)

            await qc.process_scraped_data(club.club_id, payload, date(2026, 7, 30), 2)
            after = await db.fetchval(
                "SELECT MAX(created_at) FROM quota_history WHERE club_id=$1", club.club_id)

            rows = await db.fetchval(
                "SELECT count(*) FROM quota_history WHERE club_id=$1", club.club_id)
            return first, aged, after, rows

        first, aged, after, rows = run_db(prepared_db, go)
        assert aged < first, "fixture failed to age the row"
        assert after > aged, "created_at was not refreshed on rewrite — the web " \
                             "club page would report the club as stale"
        assert rows == 1, "the repeat inserted a duplicate instead of updating"


class TestQueryVolume:
    """Guards the QuotaSchedule fix: query count must not scale with the month.

    calculate_expected_fans used to resolve the quota one date at a time, at up to
    two queries each, once per day per member — so a scrape late in the month cost
    roughly members x days x 2 sequential round trips.
    """

    @staticmethod
    def _counting_db(db):
        """Wrap the db singleton to count statements. Returns (restore, counter)."""
        counter = {"n": 0}
        originals = {name: getattr(db, name) for name in
                     ("fetch", "fetchrow", "fetchval", "execute")}

        def wrap(fn):
            async def counted(*a, **kw):
                counter["n"] += 1
                return await fn(*a, **kw)
            return counted

        for name, fn in originals.items():
            setattr(db, name, wrap(fn))

        def restore():
            for name, fn in originals.items():
                setattr(db, name, fn)

        return restore, counter

    def _scrape_cost(self, prepared_db, day):
        async def go(db):
            from services.quota_calculator import QuotaCalculator
            club = await _make_club()
            qc = QuotaCalculator()
            members = {
                str(i): {"name": f"M{i}", "trainer_id": str(i),
                         "fans": [n * 1_000_000 for n in range(1, day + 1)],
                         "join_day": 1}
                for i in range(1, 11)          # 10 members
            }
            # Seed so the run under measurement is a plain update.
            await qc.process_scraped_data(club.club_id, members, date(2026, 7, day), day)

            restore, counter = self._counting_db(db)
            try:
                await qc.process_scraped_data(
                    club.club_id, members, date(2026, 7, day), day)
            finally:
                restore()
            return counter["n"]
        return run_db(prepared_db, go)

    def test_query_count_barely_grows_with_day_of_month(self, prepared_db):
        early = self._scrape_cost(prepared_db, 5)
        late = self._scrape_cost(prepared_db, 28)
        # Before the fix this grew by roughly members x extra_days x 2
        # (10 x 23 x 2 = 460). Allow generous headroom for the per-member work
        # that legitimately exists, while still failing loudly on a regression.
        assert late - early < 60, (
            f"query count scaled with the month: day 5 = {early}, day 28 = {late}"
        )

    def test_late_month_scrape_stays_under_a_few_hundred_queries(self, prepared_db):
        late = self._scrape_cost(prepared_db, 28)
        assert late < 300, f"day-28 scrape for 10 members issued {late} queries"


class TestBombLifecycle:
    def test_bomb_activates_after_consecutive_behind_days(self, prepared_db):
        async def go(db):
            from services.quota_calculator import QuotaCalculator
            from services.bomb_manager import BombManager
            from models import Bomb
            club = await _make_club(daily_quota=10_000_000, bomb_trigger_days=3)
            qc, bm = QuotaCalculator(), BombManager()
            for day in (1, 2, 3, 4):
                await qc.process_scraped_data(
                    club.club_id,
                    {"1": {"name": "Slacker", "trainer_id": "1",
                           "fans": [0] * (day - 1) + [100_000], "join_day": 1}},
                    date(2026, 7, day), day)
                await bm.check_and_activate_bombs(club, date(2026, 7, day))
            return len(await Bomb.get_all_active(club.club_id))
        assert run_db(prepared_db, go) >= 1, "no bomb after four days far behind quota"

    def test_expire_before_leaves_current_month_bombs_alone(self, prepared_db):
        async def go(db):
            from models import Bomb, Member
            from services.quota_calculator import QuotaCalculator
            club = await _make_club()
            qc = QuotaCalculator()
            await qc.process_scraped_data(
                club.club_id,
                {"1": {"name": "A", "trainer_id": "1", "fans": [0, 1_000_000], "join_day": 1}},
                date(2026, 8, 3), 2)
            member = (await Member.get_all_active(club.club_id))[0]
            await Bomb.create(member_id=member.member_id, club_id=club.club_id,
                              activation_date=date(2026, 8, 2), days_remaining=7)
            await Bomb.expire_before(club.club_id, date(2026, 8, 1))
            return len(await Bomb.get_all_active(club.club_id))
        assert run_db(prepared_db, go) == 1, "a current-month bomb was expired"


# --------------------------------------------------------------------------- #
# manually added members — the /add_member + scrape collision
# --------------------------------------------------------------------------- #

class TestManuallyAddedMember:
    """A member added by hand has no trainer_id until a scrape sees them.

    The scrape resolves members by trainer_id, so it used to miss that row and
    insert a second one. Only trainer_name is duplicated (the unique index covers
    trainer_id, and ignores NULLs), so nothing in the schema stopped it, and the
    member's /link_trainer stayed pinned to the row that never gets quota history
    — /my_status then reported "No quota data found" forever.
    """

    def test_scrape_adopts_the_manual_row(self, prepared_db):
        async def go(db):
            from models import Member
            from services.quota_calculator import QuotaCalculator
            club = await _make_club()
            await Member.create(club.club_id, "Ghost", date(2026, 7, 1))

            await QuotaCalculator().process_scraped_data(
                club.club_id,
                {"77": {"name": "Ghost", "trainer_id": "77",
                        "fans": [0, 2_000_000], "join_day": 1}},
                date(2026, 7, 2), 2)

            rows = await db.fetch(
                "SELECT trainer_id FROM members WHERE club_id=$1 AND trainer_name='Ghost'",
                club.club_id)
            return [r["trainer_id"] for r in rows]

        assert run_db(prepared_db, go) == ["77"], "scrape duplicated the manual row"

    def test_link_survives_the_first_scrape(self, prepared_db):
        """The exact user-visible bug: /link_trainer then a scrape."""
        async def go(db):
            from models import Member, QuotaHistory, UserLink
            from services.quota_calculator import QuotaCalculator
            club = await _make_club()
            manual = await Member.create(club.club_id, "Ghost", date(2026, 7, 1))
            await UserLink.create(discord_user_id=999, member_id=manual.member_id)

            await QuotaCalculator().process_scraped_data(
                club.club_id,
                {"77": {"name": "Ghost", "trainer_id": "77",
                        "fans": [0, 2_000_000], "join_day": 1}},
                date(2026, 7, 2), 2)

            link = await UserLink.get_by_discord_id(999)
            return await QuotaHistory.get_latest_for_member(link.member_id)

        latest = run_db(prepared_db, go)
        assert latest is not None, "linked member still has no quota history"
        assert latest.cumulative_fans == 2_000_000

    def test_manual_join_date_is_not_clobbered(self, prepared_db):
        """Adoption keeps the admin's stated join date, unlike reactivation."""
        async def go(db):
            from models import Member
            from services.quota_calculator import QuotaCalculator
            club = await _make_club()
            await Member.create(club.club_id, "Ghost", date(2026, 7, 1))
            await QuotaCalculator().process_scraped_data(
                club.club_id,
                {"77": {"name": "Ghost", "trainer_id": "77",
                        "fans": [0, 2_000_000], "join_day": 1}},
                date(2026, 7, 2), 2)
            return (await Member.get_by_trainer_id(club.club_id, "77")).join_date

        assert run_db(prepared_db, go) == date(2026, 7, 1)

    def test_manual_deactivation_is_respected(self, prepared_db):
        """An admin who deactivated a row on purpose does not get it revived."""
        async def go(db):
            from models import Member
            from services.quota_calculator import QuotaCalculator
            club = await _make_club()
            manual = await Member.create(club.club_id, "Ghost", date(2026, 7, 1))
            await manual.deactivate(manual=True)

            await QuotaCalculator().process_scraped_data(
                club.club_id,
                {"77": {"name": "Ghost", "trainer_id": "77",
                        "fans": [0, 2_000_000], "join_day": 1}},
                date(2026, 7, 2), 2)
            return await db.fetchval(
                "SELECT count(*) FROM members WHERE club_id=$1 AND trainer_name='Ghost'",
                club.club_id)

        assert run_db(prepared_db, go) == 2, "manually deactivated row was adopted"

    def test_get_by_name_prefers_the_row_with_data(self, prepared_db):
        """Existing duplicates still resolve to the live row, for /link_trainer."""
        async def go(db):
            from models import Member
            from services.quota_calculator import QuotaCalculator
            club = await _make_club()
            stale = await Member.create(club.club_id, "Ghost", date(2026, 7, 1))
            await stale.deactivate(manual=True)   # keeps it out of adoption
            await QuotaCalculator().process_scraped_data(
                club.club_id,
                {"77": {"name": "Ghost", "trainer_id": "77",
                        "fans": [0, 2_000_000], "join_day": 1}},
                date(2026, 7, 2), 2)
            return (await Member.get_by_name(club.club_id, "Ghost")).trainer_id

        assert run_db(prepared_db, go) == "77"


# --------------------------------------------------------------------------- #
# biweeks on a club's own cycle (clubs.period_anchor_date)
# --------------------------------------------------------------------------- #

class TestAnchoredBiweek:
    """A biweekly club on a 14-day cycle from Oct 4, run through the real
    scraper and DB writes across two month ends. Every member's period gain
    must equal what they actually raced inside the period."""

    ANCHOR = date(2026, 10, 4)

    @staticmethod
    def _raced(member, start: date, end: date) -> int:
        """Ground truth from the fake: competition days in [start, end] after the
        join day (a join day is recorded as +0), times the member's daily gain."""
        join_comp_day = member.joined - timedelta(days=1)
        first = max(start, join_comp_day + timedelta(days=1))
        return max(0, (end - first).days + 1) * member.daily_gain

    def test_anchor_round_trips(self, prepared_db):
        async def go(db):
            from models import Club
            club = await _make_club(quota_period="biweekly")
            await club.update_settings(period_anchor_date=self.ANCHOR)
            saved = (await Club.get_by_id(club.club_id)).period_anchor_date
            await club.update_settings(period_anchor_date=None)
            cleared = (await Club.get_by_id(club.club_id)).period_anchor_date
            return saved, cleared
        assert run_db(prepared_db, go) == (self.ANCHOR, None)

    def test_period_gains_match_what_was_raced(self, prepared_db):
        async def go(db):
            from models import Club
            from services.quota_calculator import QuotaCalculator
            from services.report_generator import ReportGenerator
            from tests.fake_umamoe import FakeMember, FakeUmaMoe
            from tests.test_month_simulation import make_scraper

            anchored = await _make_club("Anchored", quota_period="biweekly",
                                        daily_quota=14_000_000)
            await anchored.update_settings(period_anchor_date=self.ANCHOR)
            anchored = await Club.get_by_id(anchored.club_id)
            calendar_club = await _make_club("Calendar", quota_period="biweekly",
                                             daily_quota=14_000_000)

            roster = [
                FakeMember(2001, "Steady", 800_000_000, 1_000_000, joined=date(2026, 9, 1)),
                FakeMember(2002, "Grinder", 750_000_000, 3_000_000, joined=date(2026, 9, 1)),
                # joins inside the Oct 18 - Oct 31 biweek
                FakeMember(2003, "MidPeriod", 300_000_000, 2_000_000, joined=date(2026, 10, 24)),
                # joins on the competition month's last day, inside Nov 29 - Dec 12
                FakeMember(2004, "MonthEnd", 200_000_000, 500_000, joined=date(2026, 12, 1)),
            ]
            by_name = {m.name: m for m in roster}
            backend = FakeUmaMoe(members=roster, sim_start=date(2026, 9, 1))
            qc = QuotaCalculator()

            mismatches, checked, headers = [], 0, {}
            d = date(2026, 9, 2)
            while d <= date(2026, 12, 16):
                scraper = make_scraper(backend, datetime(d.year, d.month, d.day, 17, tzinfo=UTC))
                parsed = await scraper.scrape()
                data_date = scraper.get_data_date()
                for club in (anchored, calendar_club):
                    await qc.process_scraped_data(
                        club.club_id, parsed, data_date, scraper.get_current_day(),
                        quota_period="biweekly")
                    summary = await qc.get_member_status_summary(
                        club.club_id, data_date, "biweekly",
                        period_anchor=club.period_anchor_date)
                    period = summary["period_info"]
                    for item in summary["on_track"] + summary["behind"]:
                        name = item["member"].trainer_name
                        want = self._raced(by_name[name], period["period_start"], data_date)
                        checked += 1
                        if item["period_fans"] != want:
                            mismatches.append((club.club_name, data_date, name,
                                               item["period_fans"], want))
                    if club is anchored and data_date in (date(2026, 10, 17), date(2026, 12, 3)):
                        embeds = ReportGenerator().create_daily_report(
                            club.club_name, 14_000_000, summary, [], data_date,
                            quota_period="biweekly", club_timezone="UTC")
                        headers[data_date] = embeds[0].description
                d += timedelta(days=1)
            return mismatches, checked, headers

        mismatches, checked, headers = run_db(prepared_db, go)
        # Sep 1 - Dec 15 for both clubs: 2 full-run members x 106 days, plus
        # MidPeriod from Oct 23 (54 days) and MonthEnd from Nov 30 (16 days).
        assert checked == 2 * (2 * 106 + 54 + 16), f"{checked} member-days checked"
        assert not mismatches, mismatches[:10]
        assert "Biweek Oct 04 – Oct 17 (day 14 of 14)" in headers[date(2026, 10, 17)]
        assert "Biweek Nov 29 – Dec 12 (day 5 of 14)" in headers[date(2026, 12, 3)]


class TestMissedDays:
    """A day uma.moe was too late for is filled by the next scrape."""

    @staticmethod
    async def _scrape(club, backend, day, fill=True):
        from services.backfill import fill_gaps
        from services.quota_calculator import QuotaCalculator
        from tests.test_month_simulation import make_scraper
        scraper = make_scraper(backend, datetime(day.year, day.month, day.day, 17, tzinfo=UTC))
        parsed = await scraper.scrape()
        data_date = scraper.get_data_date()
        added = await fill_gaps(club, parsed, data_date) if fill else 0
        await QuotaCalculator().process_scraped_data(
            club.club_id, parsed, data_date, scraper.get_current_day())
        return added

    def test_hole_matches_a_club_that_never_missed(self, prepared_db):
        async def go(db):
            from tests.fake_umamoe import FakeMember, FakeUmaMoe
            backend = FakeUmaMoe(members=[
                FakeMember(3001, "Behind", 800_000_000, 100_000, joined=date(2026, 9, 1)),
                FakeMember(3002, "Fine", 700_000_000, 9_000_000, joined=date(2026, 9, 1)),
            ], sim_start=date(2026, 9, 1))
            whole, holed = await _make_club("Whole"), await _make_club("Holed")
            added = {}
            for n in range(5, 12):
                day = date(2026, 10, n)
                await self._scrape(whole, backend, day)
                if n != 8:
                    added[n] = await self._scrape(holed, backend, day)

            async def rows(c):
                return [tuple(r) for r in await db.fetch(
                    "SELECT m.trainer_name, q.date, q.cumulative_fans, q.expected_fans, "
                    "q.deficit_surplus, q.days_behind FROM quota_history q "
                    "JOIN members m USING (member_id) WHERE q.club_id = $1 ORDER BY 1, 2",
                    c.club_id)]
            return added, await rows(whole), await rows(holed)

        added, whole, holed = run_db(prepared_db, go)
        assert added == {5: 0, 6: 0, 7: 0, 9: 2, 10: 0, 11: 0}
        assert len(whole) == 14
        assert holed == whole


class TestUnfinishedReports:
    def test_claim_is_pending_until_finished(self, prepared_db):
        async def go(db):
            from models import Club
            club = await _make_club("Pending")
            since = datetime.now(UTC) - timedelta(minutes=5)

            async def pending():
                return [c.club_id for c in await Club.get_unfinished_reports(since)]
            before = await pending()
            assert await Club.claim_report_day(club.club_id, date(2026, 10, 5))
            claimed = await pending()
            await Club.finish_report(club.club_id)
            done = await pending()
            again = await Club.claim_report_day(club.club_id, date(2026, 10, 5))
            return club.club_id, before, claimed, done, again
        cid, before, claimed, done, again = run_db(prepared_db, go)
        assert (before, claimed, done, again) == ([], [cid], [], False)
