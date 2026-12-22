"""Tests for bulk uma.moe reads: the request itself, and everything that uses it.

The HTTP tests run against a real local server that enforces the same rules
uma.moe does (30 clubs at most, numeric i64 ids).
"""
import asyncio
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace
from uuid import uuid4

import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer

from scrapers import umamoe_bulk
from scrapers.umamoe_api_scraper import UmaMoeAPIScraper
from services import live_board
from services.scrape_scheduler import ScrapeScheduler
from tests.fake_umamoe import FakeUmaMoe, default_roster
from tests.test_month_simulation import make_scraper

UTC = timezone.utc
NOW = datetime(2026, 7, 25, 17, tzinfo=UTC)


def bulk_shape(payload: dict) -> dict:
    """A single-endpoint payload the way bulk lists it."""
    return {**payload["circle"], "members": payload["members"],
            "club_rank": payload["club_rank"]}


class Server:
    """uma.moe's bulk endpoint, knowing every circle id except those in ``unknown``."""

    def __init__(self):
        self.requests, self.unknown, self.status, self.row_month = [], set(), 200, None

    async def handle(self, request):
        body = await request.json()
        self.requests.append(body)
        ids = body["circle_ids"]
        if self.status != 200:
            return web.json_response({"error": "nope"}, status=self.status)
        if any(not isinstance(i, int) or abs(i) >= 2 ** 63 for i in ids):
            return web.Response(status=422, text="expected i64")
        if len(ids) > 30:
            return web.json_response({"error": "at most 30"}, status=400)
        circles = []
        for i in dict.fromkeys(ids):
            if i in self.unknown:
                continue
            fake = FakeUmaMoe(members=default_roster(), circle_id=i)
            payload = fake.payload(body["year"], body["month"], NOW)
            for row in payload["members"]:
                row["month"] = self.row_month or row["month"]
            circles.append(bulk_shape(payload))
        return web.json_response({"circles": circles,
                                  "not_found": [i for i in ids if i in self.unknown]})


@pytest.fixture
def bulk(monkeypatch):
    """``bulk.run(*wanted)`` runs one prefetch per argument against a fresh server."""
    server = Server()

    async def no_wait(*a, **kw): pass
    monkeypatch.setattr(umamoe_bulk.umamoe_limiter, "acquire", no_wait)
    monkeypatch.setattr("utils.api_metrics.record_api_call", no_wait)
    monkeypatch.setattr(umamoe_bulk, "UMAMOE_API_KEY", "key")
    monkeypatch.setattr(umamoe_bulk, "UMAMOE_BULK_SIZE", 30)
    monkeypatch.setattr(umamoe_bulk, "_paused_until", 0.0)

    def run(*calls):
        async def go():
            app = web.Application()
            app.router.add_post("/bulk", server.handle)
            async with TestServer(app) as ts:
                monkeypatch.setattr(umamoe_bulk, "_BULK_URL", str(ts.make_url("/bulk")))
                return [await umamoe_bulk.prefetch(wanted) for wanted in calls]
        results = asyncio.run(go())
        return results[0] if len(results) == 1 else results

    server.run = run
    return server


def july(*ids):
    return [(str(i), 2026, 7) for i in ids]


class TestRequest:
    def test_clubs_are_split_into_groups_of_thirty(self, bulk):
        out = bulk.run(july(*range(1, 72)))
        assert [len(r["circle_ids"]) for r in bulk.requests] == [30, 30, 11]
        assert len(out) == 71
        assert all(r["include_members"] for r in bulk.requests)

    def test_each_month_is_asked_for_separately(self, bulk):
        out = bulk.run(july(1, 2) + [("1", 2026, 6), ("2", 2026, 6)])
        assert {(r["year"], r["month"]) for r in bulk.requests} == {(2026, 7), (2026, 6)}
        assert set(out["1"]) == {(2026, 7), (2026, 6)}

    def test_unusable_ids_never_reach_the_request(self, bulk):
        """One id uma.moe can't parse would reject the other 29 with it."""
        out = bulk.run(july(1, 2) + [(bad, 2026, 7) for bad in
                                     (None, "", "abc", "²", "-5", "0", str(10 ** 20))])
        assert sorted(bulk.requests[0]["circle_ids"]) == [1, 2]
        assert set(out) == {"1", "2"}

    def test_clubs_sharing_a_circle_all_get_it(self, bulk):
        out = bulk.run(july("7", "7", "007", "8"))
        assert sorted(bulk.requests[0]["circle_ids"]) == [7, 8]
        assert set(out) == {"7", "007", "8"}

    def test_one_club_is_left_to_the_normal_request(self, bulk):
        assert bulk.run(july(1)) == {}
        assert bulk.requests == []

    @pytest.mark.parametrize("setting,value", [("UMAMOE_BULK_SIZE", 0), ("UMAMOE_API_KEY", None)])
    def test_can_be_switched_off(self, bulk, monkeypatch, setting, value):
        monkeypatch.setattr(umamoe_bulk, setting, value)
        assert bulk.run(july(1, 2)) == {}
        assert bulk.requests == []


class TestFailure:
    @pytest.mark.parametrize("status", [400, 401, 422, 429, 503])
    def test_an_error_leaves_every_club_to_its_own_request(self, bulk, status):
        bulk.status = status
        assert bulk.run(july(1, 2)) == {}

    def test_bulk_is_left_alone_for_a_while_after_an_error(self, bulk, monkeypatch):
        bulk.status = 503
        bulk.run(july(*range(1, 100)), july(1, 2))
        assert len(bulk.requests) == 1

        bulk.status = 200
        monkeypatch.setattr(umamoe_bulk, "_paused_until", 0.0)
        assert set(bulk.run(july(1, 2))) == {"1", "2"}

    def test_server_gone(self, bulk, monkeypatch):
        monkeypatch.setattr(umamoe_bulk, "_BULK_URL", "http://127.0.0.1:9/bulk")
        assert asyncio.run(umamoe_bulk.prefetch(july(1, 2))) == {}

    def test_unknown_circle_is_reported_as_such(self, bulk):
        bulk.unknown = {2}
        out = bulk.run(july(1, 2))
        assert out["2"] == {(2026, 7): None}
        assert out["1"][(2026, 7)] is not None

    def test_rows_from_another_month_are_refused(self, bulk):
        bulk.row_month = 6
        assert bulk.run(july(1, 2)) == {}

    @pytest.mark.parametrize("data", [
        {}, {"circles": None, "not_found": None},
        {"circles": [{"circle_id": 1}]}, {"circles": [{"circle_id": 99, "members": []}]},
    ])
    def test_odd_responses_answer_nothing(self, data):
        assert umamoe_bulk._read_answers(data, [1, 2], 2026, 7) == {}


class TestScraper:
    def _scraper(self, prefetched, now=NOW):
        s = UmaMoeAPIScraper("1", now_utc=now, prefetched=prefetched)
        s.sent = []

        class Response:
            status = 500
            async def __aenter__(self): return self
            async def __aexit__(self, *a): return False
            async def text(self): return "down"

        class Session:
            async def __aenter__(self): return self
            async def __aexit__(self, *a): return False
            def get(self, url, params=None, **kw):
                s.sent.append((params["year"], params["month"]))
                return Response()

        s._session = lambda: Session()
        return s

    @pytest.fixture(autouse=True)
    def quiet(self, bulk): pass

    # Mid-month, either side of the 15:00 close, and both sides of a month boundary.
    @pytest.mark.parametrize("now", [
        NOW, datetime(2026, 7, 25, 14, 30, tzinfo=UTC), datetime(2026, 7, 25, 15, 5, tzinfo=UTC),
        datetime(2026, 8, 1, 14, tzinfo=UTC), datetime(2026, 8, 1, 16, tzinfo=UTC),
        datetime(2026, 8, 2, 16, tzinfo=UTC),
    ])
    def test_scrape_reads_the_same_either_way(self, now):
        fake = FakeUmaMoe(members=default_roster(), circle_id=1)
        single = make_scraper(fake, now)
        expected = asyncio.run(single.scrape())
        year, month = single.get_fetched_period()

        answers = umamoe_bulk._read_answers(
            {"circles": [bulk_shape(fake.payload(year, month, now))]}, [1], year, month)
        s = self._scraper({(year, month): answers[1]}, now)

        assert asyncio.run(s.scrape()) == expected
        assert s.get_meta() == single.get_meta()
        assert s.get_data_date() == single.get_data_date()
        assert s.sent == []

    def test_live_reads_the_same_either_way(self):
        fake = FakeUmaMoe(members=default_roster(), circle_id=1)
        answers = umamoe_bulk._read_answers(
            {"circles": [bulk_shape(fake.payload(2026, 7, NOW))]}, [1], 2026, 7)
        s = self._scraper({(2026, 7): answers[1]})
        assert asyncio.run(s.fetch_live()) == asyncio.run(make_scraper(fake, NOW).fetch_live())
        assert s.sent == []

    def test_a_retry_asks_uma_moe_again(self):
        s = self._scraper({(2026, 7): None})
        for _ in range(2):
            with pytest.raises(ValueError):
                asyncio.run(s.scrape())
        assert s.sent == [(2026, 7)], "the first try used the answer, the second must not"

    def test_data_for_another_month_is_not_used(self):
        fake = FakeUmaMoe(members=default_roster(), circle_id=1)
        s = self._scraper({(2026, 6): fake.payload(2026, 6, NOW)})
        with pytest.raises(ValueError):
            asyncio.run(s.scrape())
        assert s.sent == [(2026, 7)]

    def test_scrapers_do_not_use_up_each_others_data(self):
        """Two clubs on one circle, and a board closing and reopening, share it."""
        months = {(2026, 7): FakeUmaMoe(members=default_roster()).payload(2026, 7, NOW)}
        for _ in range(2):
            assert asyncio.run(self._scraper(months).scrape())


class TestScheduler:
    def _run(self, clubs, *, prefetch, worker, until, **kw):
        async def go():
            s = ScrapeScheduler(worker=worker, concurrency=8, max_retries=3,
                                prefetch=prefetch, **{"retry_delay": 0, **kw})
            s.start()
            due = datetime.now(timezone.utc) - timedelta(seconds=1)
            for c in clubs:
                s.enqueue(c, due)
            for _ in range(300):
                if until():
                    break
                await asyncio.sleep(0.01)
            s.stop()
        asyncio.run(go())

    def _clubs(self, n):
        return [SimpleNamespace(club_id=uuid4(), club_name=f"C{i}", circle_id=str(i))
                for i in range(n)]

    def test_due_clubs_share_requests_and_run_in_order(self):
        asked, ran = [], []

        async def prefetch(clubs):
            asked.append([c.circle_id for c in clubs])
            return {c.circle_id: f"data{c.circle_id}" for c in clubs}

        async def worker(club, attempt, is_final, prefetched):
            ran.append((club.circle_id, prefetched))
            return "ok"

        self._run(self._clubs(70), prefetch=prefetch, worker=worker,
                  until=lambda: len(ran) == 70)
        assert [len(a) for a in asked] == [30, 30, 10]
        assert ran == [(str(i), f"data{i}") for i in range(70)]

    def test_stale_clubs_are_fetched_again_together(self):
        asked, ran = [], []

        async def prefetch(clubs):
            asked.append(len(clubs))
            return {c.circle_id: len(asked) for c in clubs}

        async def worker(club, attempt, is_final, prefetched):
            ran.append((attempt, prefetched))
            await asyncio.sleep(0.02 * int(club.circle_id))     # they finish one by one
            return "stale" if attempt == 1 else "ok"

        self._run(self._clubs(20), prefetch=prefetch, worker=worker, retry_delay=1,
                  until=lambda: len(ran) == 40)
        assert len(ran) == 40
        assert asked[0] == 20 and sum(asked) == 40
        assert len(asked) <= 3, f"20 retries took {len(asked) - 1} requests"
        assert all(fetch == 1 for attempt, fetch in ran if attempt == 1)
        assert all(fetch > 1 for attempt, fetch in ran if attempt == 2)

    def test_a_broken_prefetch_does_not_stop_the_reports(self):
        ran = []

        async def prefetch(clubs): raise RuntimeError("boom")

        async def worker(club, attempt, is_final, prefetched):
            ran.append(prefetched)
            return "ok"

        self._run(self._clubs(5), prefetch=prefetch, worker=worker,
                  until=lambda: len(ran) == 5)
        assert ran == [None] * 5

    def test_works_without_prefetch(self):
        ran = []

        async def worker(club, attempt, is_final, prefetched):
            ran.append(prefetched)
            return "ok"

        self._run(self._clubs(5), prefetch=None, worker=worker, until=lambda: len(ran) == 5)
        assert ran == [None] * 5


class TestTasks:
    """The bot's own jobs hand the bulk data on to whoever needs it."""

    @pytest.fixture
    def tasks(self, monkeypatch):
        from bot import tasks as mod
        state = SimpleNamespace(mod=mod, asked=[], used=[], bot=mod.BotTasks(
            SimpleNamespace(get_channel=lambda _id: None)))

        async def prefetch(wanted):
            state.asked += list(wanted)
            return {cid: {(y, m): "data " + cid} for cid, y, m in state.asked}
        monkeypatch.setattr(mod.umamoe_bulk, "prefetch", prefetch)

        class Scraper:
            def __init__(self, circle_id, prefetched=None, **kw):
                state.used.append((circle_id, prefetched))
            async def scrape(self): raise mod.StaleDataError("not yet")
            async def fetch_live(self): return None
        monkeypatch.setattr(mod, "UmaMoeAPIScraper", Scraper)

        class NoLock:
            def __init__(self, *a): pass
            async def __aenter__(self): return self
            async def __aexit__(self, *a): return False
        monkeypatch.setattr(mod, "ScrapeContext", NoLock)
        return state

    def _club(self, circle_id):
        return SimpleNamespace(
            club_id=uuid4(), club_name=circle_id, circle_id=circle_id, timezone="UTC",
            report_channel_id=1, alert_channel_id=None, is_circle_id_valid=lambda: True,
            live_board_message_id=None, live_board_day=None)

    def test_daily_check(self, tasks, monkeypatch):
        from utils.jst_calendar import resolve_finalized
        async def finished(_id): pass
        monkeypatch.setattr(tasks.mod.Club, "finish_report", finished)
        club, t = self._club("11"), resolve_finalized()
        data = asyncio.run(tasks.bot._prefetch_scrapes([club]))
        assert tasks.asked == [("11", t.year, t.month)]

        status = asyncio.run(tasks.bot._scheduled_worker(club, 1, False, data["11"]))
        assert status == "stale"
        assert tasks.used == [("11", {(t.year, t.month): "data 11"})]

    def test_live_tick(self, tasks, monkeypatch):
        from utils.jst_calendar import resolve_live
        mod, t = tasks.mod, resolve_live()
        board, names, other = self._club("11"), self._club("22"), self._club("33")

        async def boards(): return [board, other]
        async def renames(): return [names]
        async def refresh(bot, club, *, prefetched=None, **kw):
            tasks.used.append((club.circle_id, prefetched))
            return "edited", None
        monkeypatch.setattr(mod.Club, "get_live_board_clubs", boards)
        monkeypatch.setattr(mod.channel_names, "clubs_needing_updates", renames)
        monkeypatch.setattr(mod, "refresh_live_board", refresh)
        minute = lambda c: -1 if c is other else (
            datetime.now(UTC).minute % mod.LIVE_BOARD_REFRESH_MIN)
        monkeypatch.setattr(mod.BotTasks, "_live_slot_minute", staticmethod(minute))

        asyncio.run(mod.BotTasks.live_board_tick.coro(tasks.bot))
        assert [a[0] for a in tasks.asked] == ["11", "22"], "only clubs due this minute"
        assert tasks.used == [(c, {(t.year, t.month): "data " + c}) for c in ("11", "22")]


class TestLiveBoardMonths:
    def _club(self, day=None):
        return SimpleNamespace(club_id=uuid4(), club_name="T", circle_id="1",
                               live_board_message_id=5 if day else None, live_board_day=day)

    def test_a_running_board_needs_the_live_month(self):
        assert live_board.months_needed(self._club(date(2026, 7, 26)), NOW) == {(2026, 7)}

    def test_closing_mid_month_needs_nothing_extra(self):
        assert live_board.months_needed(self._club(date(2026, 7, 25)), NOW) == {(2026, 7)}

    def test_closing_the_last_day_of_a_month_needs_both(self):
        now = datetime(2026, 8, 1, 15, 5, tzinfo=UTC)
        assert live_board.months_needed(self._club(date(2026, 8, 1)), now) == {(2026, 7), (2026, 8)}

    def test_rollover_makes_no_requests_of_its_own(self, monkeypatch, bulk):
        """Closing yesterday's board and opening today's both come from the bulk data."""
        now = datetime(2026, 8, 1, 15, 5, tzinfo=UTC)
        fake = FakeUmaMoe(members=default_roster(), circle_id=1)
        steps = []

        class NullSession:
            async def __aenter__(self): return self
            async def __aexit__(self, *a): return False
            def get(self, *a, **kw): raise AssertionError("made its own request")

        monkeypatch.setattr(UmaMoeAPIScraper, "_session", lambda self: NullSession())

        async def edit(bot, club, snap, *, closed, outcome=None):
            steps.append(("closed", snap.jst_day, len(snap.gains)))
            return "edited"

        async def post(bot, club, snap, outcome=None):
            steps.append(("posted", snap.jst_day, len(snap.gains)))
            return True

        monkeypatch.setattr(live_board, "_edit_existing", edit)
        monkeypatch.setattr(live_board, "_post_new", post)
        club = self._club(date(2026, 8, 1))

        async def release(message_id, day):
            club.live_board_message_id, club.live_board_day = message_id, day
        club.set_live_board_message = release

        months = {(y, m): fake.payload(y, m, now) for y, m in live_board.months_needed(club, now)}
        status, snap = asyncio.run(live_board.refresh(None, club, now_utc=now, prefetched=months))
        assert status == "posted"
        assert [s[:2] for s in steps] == [("closed", date(2026, 8, 1)), ("posted", date(2026, 8, 2))]
        assert all(s[2] for s in steps)


class TestRankLookup:
    def test_clubs_chasing_the_same_rank_share_the_lookup(self, monkeypatch, bulk):
        from scrapers import umamoe_leaderboard as lb
        hits = []

        async def handle(request):
            hits.append(request.query["page"])
            return web.json_response({"circles": [{"monthly_point": 5}]})

        async def go():
            app = web.Application()
            app.router.add_get("/list", handle)
            async with TestServer(app) as ts:
                monkeypatch.setattr(lb, "_LIST_URL", str(ts.make_url("/list")))
                for rank in (100, 100, 500, 100):
                    assert (await lb.fetch_entry_at_rank(rank))["monthly_point"] == 5
                monkeypatch.setattr(lb, "_RANK_CACHE_SEC", 0)
                await lb.fetch_entry_at_rank(100)

        monkeypatch.setattr(lb, "UMAMOE_API_KEY", "key")
        monkeypatch.setattr(lb, "_rank_cache", {})
        asyncio.run(go())
        assert hits == ["99", "499", "99"]
