"""Late uma.moe days, restarts and broken channels must not cost a club its report."""
import asyncio
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace
from uuid import uuid4

import pytest

from bot.tasks import BotTasks
from services import club_notices
from services.scrape_scheduler import ScrapeScheduler
from utils import log_throttle

UTC = timezone.utc


def club(name="C"):
    return SimpleNamespace(club_id=uuid4(), club_name=name, circle_id="1")


class TestDeadline:
    @pytest.mark.parametrize("dispatch,expected", [
        ("2026-12-17 15:02", "2026-12-17 21:02"),
        ("2026-12-17 23:00", "2026-12-18 05:00"),
        # never into the next day close, a scrape reads another day from there
        ("2026-12-17 10:00", "2026-12-17 15:00"),
        ("2026-12-17 15:00", "2026-12-17 21:00"),
    ])
    def test_window(self, dispatch, expected):
        at = lambda s: datetime.strptime(s, "%Y-%m-%d %H:%M").replace(tzinfo=UTC)
        assert BotTasks._retry_deadline(at(dispatch)) == at(expected)


class TestScheduler:
    def _run(self, window_sec, worker, until, retry_delay=0.05, max_retries=2):
        async def go():
            s = ScrapeScheduler(worker=worker, concurrency=2, max_retries=max_retries,
                                retry_delay=retry_delay,
                                deadline=lambda d: d + timedelta(seconds=window_sec))
            s.start()
            s.enqueue(club(), datetime.now(UTC))
            for _ in range(400):
                if until():
                    break
                await asyncio.sleep(0.01)
            active = set(s._active)
            s.stop()
            return active
        return asyncio.run(go())

    def test_late_data_is_still_picked_up_after_max_retries(self):
        seen = []

        async def worker(c, attempt, is_final, prefetched):
            seen.append(is_final)
            return "ok" if attempt == 5 else "stale"
        self._run(60, worker, lambda: len(seen) == 5)
        assert seen == [False] * 5

    def test_gives_up_at_the_deadline(self):
        seen = []

        async def worker(c, attempt, is_final, prefetched):
            seen.append(is_final)
            return "stale"
        active = self._run(0.4, worker, lambda: seen and seen[-1])
        assert seen[-1] is True and seen.count(True) == 1
        assert not active

    def test_cancel_drops_a_waiting_club_and_lets_it_queue_again(self):
        async def go():
            s = ScrapeScheduler(worker=None, concurrency=1, max_retries=1, retry_delay=1)
            a, b = club("a"), club("b")
            later = datetime.now(UTC) + timedelta(hours=1)
            s.enqueue(a, later)
            s.enqueue(b, later)
            assert s.cancel(a.club_id) and not s.cancel(a.club_id)
            assert [e[2]["club"] for e in s._heap] == [b]
            s.enqueue(a, later)
            assert len(s._heap) == 2
        asyncio.run(go())


class TestLogThrottle:
    def test_once_a_day_per_key(self, monkeypatch):
        log_throttle.reset()
        now = [1000.0]
        monkeypatch.setattr(log_throttle.time, "monotonic", lambda: now[0])
        assert log_throttle.should_log("a") and not log_throttle.should_log("a")
        assert log_throttle.should_log("b")
        now[0] += log_throttle.QUIET_SEC
        assert log_throttle.should_log("a")


class TestClubNotice:
    @pytest.fixture
    def setup(self, monkeypatch):
        club_notices._checked.clear()
        sent, rows = [], set()

        async def fetchval(_sql, *key):
            if key in rows:
                return None
            rows.add(key)
            return 1
        monkeypatch.setattr(club_notices.db, "fetchval", fetchval)

        class Channel:
            async def send(self, text): sent.append(text)
        guild = SimpleNamespace(unavailable=False, channels=[1])
        bot = SimpleNamespace(get_channel=lambda _: Channel(), get_guild=lambda _: guild)
        c = SimpleNamespace(club_id=uuid4(), club_name="Test", guild_id=1,
                            alert_channel_id=None, report_channel_id=5)
        return SimpleNamespace(bot=bot, club=c, sent=sent, guild=guild)

    def _warn(self, s, outcome, channel=9):
        return asyncio.run(club_notices.warn_once(
            s.bot, s.club, club_notices.LIVE_BOARD, channel, outcome))

    def test_told_once_even_after_a_restart(self, setup):
        out = {"status": "forbidden", "missing": ["Send Messages"], "timeout": None}
        assert self._warn(setup, out) and not self._warn(setup, out)
        club_notices._checked.clear()
        assert not self._warn(setup, out)
        assert len(setup.sent) == 1 and "Send Messages" in setup.sent[0]

    def test_an_unavailable_server_is_not_a_deleted_channel(self, setup):
        setup.guild.unavailable = True
        assert not self._warn(setup, {"status": "not_cached"})
        setup.guild.unavailable = False
        assert self._warn(setup, {"status": "not_cached"})

    def test_never_posts_into_the_broken_channel(self, setup):
        out = {"status": "forbidden", "missing": ["Send Messages"], "timeout": None}
        assert not self._warn(setup, out, channel=5)
        assert not setup.sent

    def test_unexplained_refusals_stay_in_the_log(self, setup):
        assert not self._warn(setup, {"status": "forbidden", "missing": [], "timeout": None})
