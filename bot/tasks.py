"""
Scheduled tasks for the Discord bot
"""
import discord
from discord.ext import tasks
from datetime import datetime, time, timedelta, timezone
import logging
import asyncio

import os
import zlib
from pathlib import Path
from typing import Dict, List, Optional

from models import Club, Member, ClubRankHistory, QuotaRequirement
from scrapers import ChronoGenesisScraper, UmaMoeAPIScraper, StaleDataError, umamoe_bulk
from scrapers.umamoe_bulk import Months
from services import (
    QuotaCalculator, BombManager, ReportGenerator, NotificationService,
    ScrapeLockManager, ScrapeContext, ScrapeScheduler,
)
from services.tally_renderer import generate_tally_image
from services import embed_style
from services.quota_calculator import BehindCount
from utils.timezone_helper import resolve_timezone
from utils.jst_calendar import ROLLOVER_UTC_HOUR, resolve_finalized
from utils.permissions import (
    post_requirements, missing_channel_permissions, timeout_note,
    describe_channel_access, describe_channel_overwrites,
    resolution_fingerprint,
)
from services.backup_service import create_backup, find_pg_dump
from services.live_board import months_needed, refresh as refresh_live_board
from services.health_monitor import health
from services import channel_names
from services import recruiting
from services import club_notices
from services.backfill import fill_gaps
from config.settings import (
    USE_UMAMOE_API, SCRAPE_ROLLOVER_GRACE_SEC, SCRAPE_MAX_FRESHNESS_RETRIES,
    SCRAPE_FRESHNESS_RETRY_DELAY_SEC, SCRAPE_MAX_CONCURRENCY,
    DATABASE_URL, DB_BACKUP_ENABLED, DB_BACKUP_DIR, DB_BACKUP_KEEP,
    DB_BACKUP_UTC_TIME, DB_BACKUP_TIMEOUT_SEC, LIVE_BOARD_REFRESH_MIN,
    UMAMOE_BULK_SIZE, SCRAPE_STALE_RETRY_HOURS, SCRAPE_DORMANT_DAYS,
)

logger = logging.getLogger(__name__)


async def _send(channel, club_name: str, purpose: str, *,
                files: bool = False, **kwargs) -> bool:
    """Post into a club's channel, treating a refusal as a diagnosis, not a crash.

    Every send in the daily check used to go out bare. A channel the bot could
    not post in therefore raised ``Forbidden`` out of the report step into a
    handler whose own first move was to send an error embed *to the same
    channel* — which raised again, into the outer handler, which sent a third
    time. A permission problem consequently surfaced as ``Fatal error in daily
    check`` with a traceback naming neither the channel nor the permission, and
    the cause had to be guessed at from Discord instead of read from the log.

    Returns True when the message went out. Callers that were only reporting an
    error can ignore that; the point is that they no longer bury it.
    """
    if channel is None:
        return False
    try:
        await channel.send(**kwargs)
        return True
    except discord.Forbidden as e:
        _log_forbidden(channel, club_name, purpose, e, files=files)
        return False
    except discord.HTTPException as e:
        logger.error(
            f"❌ Could not post {purpose} for {club_name} in "
            f"#{getattr(channel, 'id', '?')} — HTTP {e.status}, code {e.code}: {e.text}"
        )
        return False


def _log_forbidden(channel, club_name: str, purpose: str,
                   e: discord.Forbidden, *, files: bool = False) -> None:
    """Name the missing permission in one line where it can be named.

    Mirrors the channel-rename path: a cause we can identify is the whole story
    and gets a single line, and only a refusal we cannot account for is worth the
    full kit. Printing the deep diagnostics for the ordinary case buries the
    answer in four lines of noise.
    """
    cid = getattr(channel, 'id', '?')
    me = getattr(getattr(channel, 'guild', None), 'me', None)
    needs = post_requirements(channel, files=files)
    try:
        lacking = missing_channel_permissions(channel, me, *needs)
    except Exception:
        lacking = None

    if timeout_note(me):
        logger.error(
            f"❌ Can't post {purpose} for {club_name} in #{cid} — the bot is timed "
            f"out in this server, which masks every permission until it is lifted"
        )
        return

    if lacking:
        logger.error(
            f"❌ Can't post {purpose} for {club_name} in #{cid} — missing "
            f"{', '.join(lacking)}. Edit Channel → Permissions → add the bot → "
            f"allow {', '.join(lacking)}"
        )
        return

    # Everything we need reads as granted and Discord refused anyway. Nothing
    # here is inferable from the symptom, so this is the case that earns the
    # whole kit — including how the permission set was resolved, which is what
    # tells a user-installed app apart from a misconfigured channel.
    #
    # Guarded as a whole: this runs inside a failure handler, so it must not
    # produce a second failure — a diagnostic that raises would let a Forbidden
    # escape the report step instead of being logged.
    try:
        logger.error(
            f"❌ Unexplained refusal posting {purpose} for {club_name} in #{cid} — "
            f"HTTP {e.status}, code {e.code}: {e.text} · "
            f"{describe_channel_access(channel, me, *needs)}"
        )
        logger.error(f"   overwrites on {cid} — {describe_channel_overwrites(channel, me, *needs)}")
        logger.error(f"   how {cid} resolved — {resolution_fingerprint(channel, me)}")
    except Exception as diag_err:
        logger.error(
            f"❌ Refused posting {purpose} for {club_name} in #{cid} "
            f"(HTTP {e.status}, code {e.code}) and the diagnostics failed too: {diag_err}"
        )


class BotTasks:
    """Manages scheduled tasks for the bot"""

    def __init__(self, bot):
        self.bot = bot
        self.quota_calculator = QuotaCalculator()
        self.bomb_manager = BombManager()
        self.report_generator = ReportGenerator()
        self.notification_service = NotificationService(bot)

        # Parse the backup time once; fall back to a quiet default if malformed.
        try:
            bh, bm = map(int, DB_BACKUP_UTC_TIME.split(":"))
            self._backup_time = time(bh, bm)
        except Exception:
            logger.warning(
                f"Invalid DB_BACKUP_UTC_TIME '{DB_BACKUP_UTC_TIME}', defaulting to 03:30 UTC"
            )
            self._backup_time = time(3, 30)

        # Time-ordered dispatcher: the tick enqueues due clubs, the scheduler
        # releases them in dispatch order and re-queues fetches that came back
        # stale (uma.moe hadn't finalized that circle yet).
        self.scheduler = ScrapeScheduler(
            worker=self._scheduled_worker,
            concurrency=SCRAPE_MAX_CONCURRENCY,
            max_retries=SCRAPE_MAX_FRESHNESS_RETRIES,
            retry_delay=SCRAPE_FRESHNESS_RETRY_DELAY_SEC,
            prefetch=self._prefetch_scrapes,
            prefetch_size=UMAMOE_BULK_SIZE,
            deadline=self._retry_deadline,
        )

        logger.info("Multi-club tasks configured - time-ordered scheduler, tick every minute")

    def start_tasks(self):
        """Start all scheduled tasks"""
        self.scheduler.start()
        self.scrape_tick.start()
        self.live_board_tick.start()
        self.health_tick.start()
        self.recruit_stats_tick.start()
        if DB_BACKUP_ENABLED:
            self.daily_backup.change_interval(time=self._backup_time)
            self.daily_backup.start()
            # Resolve the directory so the log is unambiguous — DB_BACKUP_DIR is
            # relative to the working directory, which systemd sets.
            logger.info(
                f"Daily DB backup enabled at {self._backup_time.strftime('%H:%M')} UTC "
                f"→ {Path(DB_BACKUP_DIR).resolve()} (keeping {DB_BACKUP_KEEP})"
            )
            # Check the one external dependency now rather than discovering it
            # missing at 03:30, when nobody is watching the logs.
            if not find_pg_dump():
                logger.warning(
                    "⚠️ pg_dump not found — daily backups WILL FAIL. Install it with "
                    "`sudo apt install postgresql-client`, or set PG_DUMP_PATH if it "
                    "lives somewhere unusual. Check with /backup status."
                )
        else:
            logger.info("Daily DB backup disabled (DB_BACKUP_ENABLED=false)")
        logger.info("Scheduled tasks started (per-minute tick + rank-ordered scheduler)")

    def stop_tasks(self):
        """Stop all scheduled tasks"""
        self.scrape_tick.cancel()
        self.live_board_tick.cancel()
        self.health_tick.cancel()
        self.recruit_stats_tick.cancel()
        if self.daily_backup.is_running():
            self.daily_backup.cancel()
        self.scheduler.stop()
        logger.info("Scheduled tasks stopped")

    @tasks.loop(time=time(3, 30))
    async def daily_backup(self):
        """Dump the database once a day and prune to the retention limit.

        Runs in-process so backups need no cron entry or VPS-side setup. Failures
        are logged and never interrupt scraping — a missing backup is a problem to
        fix, not a reason to stop reporting.
        """
        result = await create_backup(
            database_url=DATABASE_URL,
            backup_dir=Path(DB_BACKUP_DIR),
            keep=DB_BACKUP_KEEP,
            timeout_sec=DB_BACKUP_TIMEOUT_SEC,
        )
        health.record("backup", result.ok)
        if not result.ok:
            logger.error(f"❌ Daily DB backup failed: {result.error}")

    @daily_backup.before_loop
    async def before_daily_backup(self):
        await self.bot.wait_until_ready()

    @tasks.loop(minutes=1)
    async def health_tick(self):
        """Re-evaluate component health and announce anything that changed.

        Deliberately its own loop rather than a step inside the others: the
        thing it most needs to detect is one of those loops having stopped, and
        a check that rides along with them stops when they do.

        Nothing here can catch this loop dying, or the process exiting. That is
        the external prober's half of the job — see ``/health``.
        """
        try:
            await health.sweep()
        except Exception as e:
            logger.error(f"health_tick failed: {e}", exc_info=True)

        # After the sweep and outside its try: a sweep that failed is all the
        # more reason to let the outside world know this process is still here.
        await health.ping()

    @health_tick.before_loop
    async def before_health_tick(self):
        await self.bot.wait_until_ready()

    @tasks.loop(minutes=60)
    async def recruit_stats_tick(self):
        """Keep recruiting posts' uma.moe stats fresh, in small batches."""
        try:
            await recruiting.refresh_due_posts()
        except Exception as e:
            logger.error(f"recruit_stats_tick failed: {e}", exc_info=True)
        try:
            await recruiting.refresh_due_clubs()
        except Exception as e:
            logger.error(f"recruit_stats_tick (clubs) failed: {e}", exc_info=True)

    @recruit_stats_tick.before_loop
    async def before_recruit_stats_tick(self):
        await self.bot.wait_until_ready()

    @tasks.loop(minutes=1)
    async def live_board_tick(self):
        """Refresh live boards and tracking channel names, spread across the cycle.

        Each club gets a stable slot minute derived from its id, so the Discord
        edits come in small groups and each minute's clubs share one bulk request.
        The spread also matches reality: uma.moe's live batch reaches
        lower-ranked circles several minutes after the top ones.

        The cycle is ``LIVE_BOARD_REFRESH_MIN`` long, tracking how often uma.moe
        actually rewrites live_points. A poll landing on unchanged figures skips
        the Discord edit rather than rewriting the same embed.

        Two features share the slot because they want the same figures: a club
        running both gets its board edit and its channel renames out of a single
        fetch. A club that only wants renamed channels is polled here too — it
        needs the live data just as much, it simply has no message to post.
        """
        health.beat("live_board_tick")
        now_utc = datetime.now(timezone.utc)

        try:
            board_clubs = await Club.get_live_board_clubs()
            name_clubs = await channel_names.clubs_needing_updates()
        except Exception as e:
            logger.error(f"live_board_tick: failed to load clubs: {e}", exc_info=True)
            return

        # One entry per club, remembering which of the two it is due for.
        merged = {c.club_id: c for c in board_clubs}
        merged.update({c.club_id: c for c in name_clubs})
        wants_board = {c.club_id for c in board_clubs}
        wants_names = {c.club_id for c in name_clubs}

        slot = now_utc.minute % LIVE_BOARD_REFRESH_MIN
        due = [c for c in merged.values() if self._live_slot_minute(c) == slot]
        prefetched = await umamoe_bulk.prefetch(
            (c.circle_id, year, month) for c in due for year, month in months_needed(c, now_utc)
        )
        for club in due:
            try:
                await self._live_slot(club, now_utc,
                                      board=club.club_id in wants_board,
                                      names=club.club_id in wants_names,
                                      prefetched=prefetched.get(club.circle_id))
            except Exception as e:
                # One club's slot must never take down the others.
                logger.error(
                    f"live_board_tick: {club.club_name} failed: {e}", exc_info=True
                )

    async def _live_slot(self, club: Club, now_utc: datetime, *,
                         board: bool, names: bool,
                         prefetched: Optional[Months] = None) -> None:
        """Run one club's slot: refresh its board and/or its channel names.

        The snapshot is fetched once and used for both. When the club has no
        board, the fetch happens here instead — same call, no message.
        """
        if board:
            outcome: dict = {}
            status, snap = await refresh_live_board(self.bot, club, now_utc=now_utc,
                                                    skip_unchanged=True, prefetched=prefetched,
                                                    outcome=outcome)
            if status == "failed":
                await club_notices.warn_once(self.bot, club, club_notices.LIVE_BOARD,
                                             club.live_board_channel_id, outcome)
        else:
            snap = await UmaMoeAPIScraper(club.circle_id, now_utc=now_utc,
                                          prefetched=prefetched).fetch_live()

        if not names or snap is None:
            return

        # Best-effort and deliberately last: a rename that fails must not affect
        # the board, which is the surface people actually read.
        try:
            result = await channel_names.apply_for_club(
                self.bot, club, channel_names.context_from_live(club, snap)
            )
            for channel_id, outcome in result["per_channel"].items():
                if outcome["status"] in ("forbidden", "not_cached"):
                    await club_notices.warn_once(self.bot, club, club_notices.CHANNEL_NAME,
                                                 channel_id, outcome)
        except Exception as e:
            logger.error(
                f"live_board_tick: channel names failed for {club.club_name}: {e}",
                exc_info=True,
            )

    @staticmethod
    def _live_slot_minute(club: Club) -> int:
        """Stable slot within the refresh cycle, so load spreads deterministically."""
        return zlib.crc32(str(club.club_id).encode()) % LIVE_BOARD_REFRESH_MIN

    @live_board_tick.before_loop
    async def before_live_board_tick(self):
        await self.bot.wait_until_ready()

    @tasks.loop(minutes=1)
    async def scrape_tick(self):
        """Every minute, enqueue any club that's reached its scrape time.

        Enqueueing (not running) lets the scheduler release clubs in rank order
        and stagger the 17:00 default clump across the rollout window.
        """
        health.beat("scrape_tick")
        now_utc = datetime.now(timezone.utc)

        try:
            clubs = await Club.get_all_active()
        except Exception as e:
            logger.error(f"scrape_tick: failed to load clubs: {e}", exc_info=True)
            return

        for club in clubs:
            try:
                club_tz = resolve_timezone(club.timezone)
                now_in_club_tz = now_utc.astimezone(club_tz)
                current_date = now_in_club_tz.date()

                effective = self._effective_scrape_time(club, now_utc)
                target_hour = effective.hour
                target_minute = effective.minute

                if not (now_in_club_tz.hour == target_hour and now_in_club_tz.minute >= target_minute):
                    continue

                # Durable claim — an in-memory marker was lost on restart, so a
                # bot coming back up mid-trigger-hour re-posted the whole report.
                if not await Club.claim_report_day(club.club_id, current_date):
                    continue

                dispatch_dt, held = await self._compute_dispatch_utc(club, now_utc)
                tag = "held for rollover grace" if held else "on time"
                pinned = " · pinned to day close (live board)" if club.live_board_enabled else ""
                logger.info(
                    f"⏰ {club.club_name} due ({now_in_club_tz.strftime('%H:%M')} {club.timezone}) — "
                    f"dispatch {dispatch_dt.strftime('%H:%M:%S')} UTC [{tag}]{pinned}"
                )
                self.scheduler.enqueue(club, dispatch_dt)

            except Exception as e:
                logger.error(f"scrape_tick: error for {club.club_name}: {e}", exc_info=True)
                continue

    @staticmethod
    def _effective_scrape_time(club: Club, now_utc: datetime) -> time:
        """When this club should be scraped, in its own timezone.

        Clubs running a live board are pinned to the competition day close
        (15:00 UTC) rather than their configured time. The board finalises that
        day at the close, so scraping earlier would leave the daily report a day
        behind the board it sits next to — two surfaces disagreeing about the
        same club on the same screen.

        Clubs without a live board keep whatever time they set.

        Recomputed from ``now_utc`` on every tick, so the local equivalent of
        15:00 UTC follows the club's DST rather than drifting an hour twice a year.
        """
        if not club.live_board_enabled:
            return club.scrape_time

        tz = resolve_timezone(club.timezone)
        close_local = now_utc.replace(
            hour=ROLLOVER_UTC_HOUR, minute=0, second=0, microsecond=0
        ).astimezone(tz)
        return time(close_local.hour, close_local.minute)

    async def _compute_dispatch_utc(self, club: Club, now_utc: datetime):
        """Decide when a due club should actually be fetched.

        Returns (dispatch_dt_utc, blocked_by_rollover).

        A club's target JST day finalizes at 15:00 UTC, so a scrape scheduled in
        the minutes right after that can beat uma.moe's write for this particular
        circle. Hold those until a short grace period has passed.

        The scraper reads ``circle.last_updated`` and raises StaleDataError when
        the target day genuinely hasn't finalized, so the scheduler re-queues on
        fact rather than a rank-based readiness guess.
        """
        club_tz = resolve_timezone(club.timezone)
        effective = self._effective_scrape_time(club, now_utc)
        target_local = club_tz.localize(
            datetime.combine(now_utc.astimezone(club_tz).date(),
                             time(effective.hour, effective.minute))
        )
        target_utc = target_local.astimezone(timezone.utc)

        # The finalize for the day this scrape will read.
        rollover = target_utc.replace(
            hour=ROLLOVER_UTC_HOUR, minute=0, second=0, microsecond=0
        )
        if target_utc < rollover:
            # Scheduled before today's finalize — it reads the previous JST day,
            # which settled 24h ago. Nothing to wait for.
            return target_utc, False

        fresh_at = rollover + timedelta(seconds=SCRAPE_ROLLOVER_GRACE_SEC)
        if target_utc >= fresh_at:
            return target_utc, False
        return fresh_at, True

    @staticmethod
    def _last_day_close(now_utc: datetime) -> datetime:
        close = now_utc.replace(hour=ROLLOVER_UTC_HOUR, minute=0, second=0, microsecond=0)
        return close if close <= now_utc else close - timedelta(days=1)

    @classmethod
    def _retry_deadline(cls, dispatch_dt: datetime) -> datetime:
        """How long a club waiting on uma.moe is retried.

        Never past the next day close: from then on a scrape reads another day.
        """
        return min(dispatch_dt + timedelta(hours=SCRAPE_STALE_RETRY_HOURS),
                   cls._last_day_close(dispatch_dt) + timedelta(days=1))

    async def _resume_unfinished(self) -> None:
        """Queue reports again that were claimed before a restart but never ran."""
        now_utc = datetime.now(timezone.utc)
        try:
            clubs = await Club.get_unfinished_reports(self._last_day_close(now_utc))
        except Exception as e:
            logger.error(f"Couldn't load unfinished reports: {e}", exc_info=True)
            return
        for club in clubs:
            self.scheduler.enqueue(club, now_utc)
        if clubs:
            logger.info(f"Picked up {len(clubs)} report(s) the restart interrupted")

    async def _prefetch_scrapes(self, clubs: List[Club]) -> Dict[str, Months]:
        """Bulk-read the month these clubs' daily checks are about to need."""
        if not USE_UMAMOE_API:
            return {}
        target = resolve_finalized()
        return await umamoe_bulk.prefetch((c.circle_id, target.year, target.month) for c in clubs)

    async def _scheduled_worker(self, club: Club, attempt: int, is_final: bool,
                                prefetched: Optional[Months] = None) -> str:
        """Adapter the scheduler calls. Returns 'ok' | 'stale' | 'failed'."""
        if attempt > 1:
            # retries can run hours later, so use the club's settings as they are now
            club = await Club.get_by_id(club.club_id)
            if club is None or not club.is_active:
                return "ok"
        status = await self.daily_check_for_club(club, attempt=attempt, is_final=is_final,
                                                 prefetched=prefetched)
        if status != "stale" or is_final:
            await Club.finish_report(club.club_id)
        return status

    async def daily_check_for_club(self, club: Club, attempt: int = 1, is_final: bool = True,
                                   prefetched: Optional[Months] = None) -> str:
        """Daily quota check and report generation for a specific club"""
        logger.info("=" * 80)
        logger.info(f"Starting daily check for {club.club_name}")
        logger.info("=" * 80)

        try:
            async with ScrapeContext(club.club_id, f"tasks_{club.club_name}"):
                report_channel = self.bot.get_channel(club.report_channel_id)
                alert_channel = self.bot.get_channel(club.alert_channel_id or club.report_channel_id)

                # no channel still scrapes and saves; the posts just go nowhere
                if not report_channel:
                    logger.warning(
                        f"Report channel {club.report_channel_id} not found for {club.club_name}, "
                        f"saving data without posting"
                    )

                if not alert_channel:
                    logger.warning(f"Alert channel not found for {club.club_name}, using report channel")
                    alert_channel = report_channel

                club_tz = resolve_timezone(club.timezone)
                current_datetime = datetime.now(club_tz)
                current_date = current_datetime.date()

                max_retries = 3
                retry_delay = 10

                scraped_data = None
                current_day = None
                last_error = None
                stale = False

                # STEP 1: Select and initialize scraper with validation
                if USE_UMAMOE_API:
                    if not club.circle_id:
                        logger.error(f"No circle_id configured for {club.club_name} (required when Uma.moe API is enabled)")
                        error_embed = self.report_generator.create_error_report(
                            club.club_name,
                            f"⚠️ **Missing Circle ID for {club.club_name}**\n\n"
                            f"Uma.moe API is enabled but no circle_id has been set.\n\n"
                            f"**To fix this:**\n"
                            f"Use `/edit_club club:{club.club_name} circle_id:<numeric_id>`\n\n"
                            f"**How to find your Circle ID:**\n"
                            f"1. Go to https://uma.moe/circles/\n"
                            f"2. Search for **{club.club_name}**\n"
                            f"3. Copy the number from the URL"
                        )
                        await _send(report_channel, club.club_name,
                                    "the missing-circle-ID notice", embed=error_embed)
                        return "failed"

                    if not club.is_circle_id_valid():
                        logger.error(f"Invalid circle_id format for {club.club_name}: '{club.circle_id}' (must be numeric)")
                        error_embed = self.report_generator.create_error_report(
                            club.club_name,
                            club.get_circle_id_help_message()
                        )
                        await _send(report_channel, club.club_name,
                                    "the invalid-circle-ID notice", embed=error_embed)
                        return "failed"

                    scraper = UmaMoeAPIScraper(club.circle_id, prefetched=prefetched)
                    logger.info(f"Using Uma.moe API scraper for {club.club_name} (circle_id: {club.circle_id})")
                else:
                    scraper = ChronoGenesisScraper(club.scrape_url)
                    logger.info(f"Using ChronoGenesis scraper for {club.club_name}")

                # STEP 2: Scrape with retries
                for scrape_attempt in range(1, max_retries + 1):
                    try:
                        logger.info(f"🔍 Scraping {club.club_name} (attempt {scrape_attempt}/{max_retries})...")
                        scraped_data = await scraper.scrape()
                        current_day = scraper.get_current_day()

                        if scraped_data:
                            logger.info(f"✅ Scraping successful for {club.club_name} ({len(scraped_data)} members found)")
                            break
                        else:
                            raise ValueError("Scraper returned empty data")

                    except StaleDataError as e:
                        # Data isn't a failure — it just hasn't rolled out yet. Don't
                        # burn the quick local retries (rollout takes minutes); let the
                        # scheduler re-queue this club on a longer, rank-aware delay.
                        last_error = e
                        stale = True
                        logger.warning(f"🕒 {club.club_name} data not fresh yet (scheduler attempt {attempt}): {e}")
                        break

                    except Exception as e:
                        last_error = e
                        logger.error(f"❌ Scraping failed for {club.club_name} (attempt {scrape_attempt}/{max_retries}): {e}")

                        if scrape_attempt < max_retries:
                            logger.info(f"Retrying in {retry_delay} seconds...")
                            await asyncio.sleep(retry_delay)
                            retry_delay *= 2

                # STEP 2b: Data still rolling out — hand back to the scheduler to re-queue
                if stale and not scraped_data:
                    last_write = getattr(last_error, 'last_write', None)
                    dormant = last_write is not None and (
                        datetime.now(timezone.utc) - last_write > timedelta(days=SCRAPE_DORMANT_DAYS))
                    if is_final or (dormant and attempt >= SCRAPE_MAX_FRESHNESS_RETRIES):
                        logger.error(
                            f"{club.club_name}: data still not fresh after {attempt} "
                            f"scheduler attempts — giving up for today."
                        )
                        error_embed = self.report_generator.create_error_report(
                            club.club_name,
                            "⏳ **Data not available yet**\n\n"
                            "Uma.moe hadn't finished rolling out today's update for this club "
                            "after several retries. This is usually temporary.\n\n"
                            f"Run `/force_check club:{club.club_name}` in a bit to retry manually."
                        )
                        await _send(report_channel, club.club_name,
                                    "the data-not-ready notice", embed=error_embed)
                        return "failed"
                    return "stale"

                # STEP 3: Handle scraping failure
                if not scraped_data:
                    error_msg = (
                        f"Failed to scrape data after {max_retries} attempts.\n\n"
                        f"**Last error:** {str(last_error)}\n\n"
                        f"**Most likely cause:**\n"
                        f"• Data for the target day not yet finalized on Uma.moe\n"
                        f"• Uma.moe finalizes each competition day at 15:00 UTC (00:00 JST)\n\n"
                        f"**Other possible causes:**\n"
                        f"• Uma.moe API is down or unreachable\n"
                        f"• Network timeout\n"
                        f"• Invalid circle_id\n\n"
                        f"**What to do:**\n"
                        f"• Wait a few hours and try `/force_check` again\n"
                        f"• Check uma.moe directly to verify data availability"
                    )
                    logger.error(f"Scraping failed for {club.club_name}: {error_msg}")

                    error_embed = self.report_generator.create_error_report(club.club_name, error_msg)
                    await _send(report_channel, club.club_name,
                                "the scrape-failure notice", embed=error_embed)
                    await _send(
                        report_channel, club.club_name, "the manual-intervention notice",
                        content=(
                            f"⚠️ **Manual intervention required for {club.club_name}!**\n"
                            f"Administrators can run `/force_check club:{club.club_name}` to retry manually."
                        ),
                    )
                    return "failed"

                # Use the scraper's data date in case of previous-month fallback (e.g. Day 1)
                data_date = scraper.get_data_date()
                if data_date:
                    current_date = data_date
                    logger.info(f"Using scraper's data date: {current_date} (previous-month fallback)")

                # Extract and persist club rank data (Uma.moe API only)
                rank_data = None
                if isinstance(scraper, UmaMoeAPIScraper):
                    monthly_rank = scraper.get_monthly_rank()
                    last_month_rank = scraper.get_last_month_rank()
                    yesterday_rank = scraper.get_yesterday_rank()

                    if monthly_rank is not None:
                        try:
                            await ClubRankHistory.save(club.club_id, current_date, monthly_rank, monthly_rank)
                        except Exception as e:
                            logger.error(f"Failed to save rank data for {club.club_name}: {e}", exc_info=True)

                        rank_data = {
                            'monthly_rank': monthly_rank,
                            'last_month_rank': last_month_rank,
                            'yesterday_rank': yesterday_rank,
                        }
                        logger.info(
                            f"Rank data for {club.club_name}: "
                            f"monthly={monthly_rank}, yesterday={yesterday_rank}, "
                            f"last_month={last_month_rank}"
                        )

                        # Best-effort: how far to the next rank milestone. Never let
                        # this optional enrichment break the daily report.
                        try:
                            from services.promotion_calculator import compute_promotion
                            # Our own standing is in the scrape already, unless it read
                            # last month while the leaderboard has moved on.
                            standing = {}
                            today = datetime.now()
                            if scraper.get_fetched_period() == (today.year, today.month):
                                standing = {'current_rank': monthly_rank,
                                            'our_fans': scraper.get_meta().monthly_point}
                            promo = await compute_promotion(club, **standing)
                            if promo and not promo.already_reached and promo.fans_needed:
                                rank_data['promotion'] = {
                                    'target_rank': promo.target_rank,
                                    'fans_needed': promo.fans_needed,
                                    'extra_per_day': promo.extra_per_day,
                                    'days_remaining': promo.days_remaining,
                                }
                        except Exception as e:
                            logger.warning(f"Promotion calc failed for {club.club_name}: {e}")

                # Channel names tracking this club's figures. Clubs running the
                # live board have already had these updated within the hour; this
                # is the path that keeps a club without one current, and either way
                # it writes the finalized numbers for the day that just closed.
                if isinstance(scraper, UmaMoeAPIScraper):
                    try:
                        await channel_names.apply_for_club(
                            self.bot, club,
                            channel_names.context_from_meta(club, scraper.get_meta()),
                        )
                    except Exception as e:
                        logger.warning(
                            f"Channel name update failed for {club.club_name}: {e}"
                        )

                # Days missed earlier this month, before today's so streaks count them
                if isinstance(scraper, UmaMoeAPIScraper):
                    try:
                        await fill_gaps(club, scraped_data, current_date)
                    except Exception as e:
                        logger.warning(f"Couldn't fill missed days for {club.club_name}: {e}")

                # STEP 4: Process the scraped data
                try:
                    logger.info(f"⚙️ Processing scraped data for {club.club_name}...")
                    new_members, updated_members = await self.quota_calculator.process_scraped_data(
                        club.club_id, scraped_data, current_date, current_day,
                        quota_period=club.quota_period
                    )
                    logger.info(f"✅ Data processed for {club.club_name}: {updated_members} members updated, {new_members} new members")
                    # saved: from here a restart must not run it again (bombs, DMs, posts)
                    await Club.finish_report(club.club_id)

                except Exception as e:
                    logger.error(f"❌ Error processing scraped data for {club.club_name}: {e}", exc_info=True)
                    error_embed = self.report_generator.create_error_report(
                        club.club_name,
                        f"Data processing failed: {str(e)}"
                    )
                    await _send(report_channel, club.club_name,
                                "the data-processing error", embed=error_embed)
                    return "failed"

                # STEP 5: Bomb management
                newly_activated_bombs = []
                deactivated_bombs = []
                members_to_kick = []

                if club.bombs_enabled:
                    try:
                        logger.info(f"💣 Checking for bomb activations in {club.club_name}...")
                        newly_activated_bombs = await self.bomb_manager.check_and_activate_bombs(club, current_date)

                        logger.info(f"⏳ Updating bomb countdowns for {club.club_name}...")
                        await self.bomb_manager.update_bomb_countdowns(club.club_id, current_date)

                        logger.info(f"✅ Checking for bomb deactivations in {club.club_name}...")
                        deactivated_bombs = await self.bomb_manager.check_and_deactivate_bombs(club.club_id, current_date)

                        logger.info(f"🚨 Checking for expired bombs in {club.club_name}...")
                        members_to_kick = await self.bomb_manager.check_expired_bombs(club.club_id)

                        logger.info(
                            f"Bomb management complete for {club.club_name}: "
                            f"{len(newly_activated_bombs)} activated, "
                            f"{len(deactivated_bombs)} deactivated, "
                            f"{len(members_to_kick)} to kick"
                        )

                    except Exception as e:
                        logger.error(f"❌ Error during bomb management for {club.club_name}: {e}", exc_info=True)
                        newly_activated_bombs = []
                        deactivated_bombs = []
                        members_to_kick = []
                else:
                    logger.info(f"⏭️ Skipping bomb management for {club.club_name} (bombs disabled)")

                # How this club counts days behind, for its DMs, report and alerts
                try:
                    behind = await BehindCount.for_club(club, current_date)
                except Exception as e:
                    logger.error(f"❌ Couldn't load the days-behind rule for {club.club_name}: {e}", exc_info=True)
                    behind = BehindCount()

                # STEP 6: Send DM notifications to linked users
                try:
                    if newly_activated_bombs:
                        logger.info(f"📨 Sending bomb activation DMs for {club.club_name}...")
                        await self.notification_service.send_bomb_notifications(
                            club.club_name, newly_activated_bombs, behind, club.bomb_trigger_days)

                    if deactivated_bombs:
                        logger.info(f"📨 Sending bomb deactivation DMs for {club.club_name}...")
                        for item in deactivated_bombs:
                            member = item['member']
                            await self.notification_service.send_bomb_deactivation_notification(club.club_name, member)

                    # Send deficit notifications
                    status_summary = await self.quota_calculator.get_member_status_summary(
                        club.club_id, current_date, quota_period=club.quota_period,
                        period_anchor=club.period_anchor_date, days_mode=behind.mode,
                    )
                    if status_summary['behind']:
                        logger.info(f"📨 Sending deficit notifications for {club.club_name}...")
                        await self.notification_service.send_deficit_notifications(
                            club.club_name, status_summary['behind'], behind,
                            club.bomb_trigger_days if club.bombs_enabled else None)

                except Exception as e:
                    logger.error(f"❌ Error sending DM notifications for {club.club_name}: {e}", exc_info=True)

                # STEP 7: Generate and send reports
                try:
                    logger.info(f"📊 Generating daily report for {club.club_name}...")
                    status_summary = await self.quota_calculator.get_member_status_summary(
                        club.club_id, current_date, quota_period=club.quota_period,
                        period_anchor=club.period_anchor_date, days_mode=behind.mode,
                    )

                    if club.bombs_enabled:
                        bombs_data = await self.bomb_manager.get_active_bombs_with_members(club.club_id)
                    else:
                        bombs_data = []

                    effective_quota = await QuotaRequirement.get_quota_for_date(club.club_id, current_date)

                    # The club's own text above the report (a role ping, say)
                    # rides on whichever post goes out first.
                    report_style = embed_style.resolve(embed_style.REPORT, club)
                    report_text = self.report_generator.daily_report_message(
                        club.club_name, effective_quota, status_summary, bombs_data, current_date,
                        rank_data=rank_data, quota_period=club.quota_period, style=report_style,
                    )
                    lead = ({'content': report_text, 'allowed_mentions': embed_style.MENTIONS}
                            if report_text else {})

                    if club.image_report_enabled:
                        monthly_rank = rank_data.get("monthly_rank") if rank_data else None
                        img_path = None
                        sent = False
                        try:
                            img_path = await generate_tally_image(
                                club.club_id, club.club_name, current_date,
                                quota=effective_quota, quota_period=club.quota_period,
                                monthly_rank=monthly_rank,
                            )
                            sent = await _send(
                                report_channel, club.club_name, "the tally image report",
                                files=True,
                                file=discord.File(str(img_path), filename="quota_report.png"),
                                **lead,
                            )
                            if sent:
                                logger.info(f"✅ Tally image report sent for {club.club_name}")
                        except Exception as img_err:
                            logger.error(f"❌ Tally image failed for {club.club_name}: {img_err}", exc_info=True)
                        finally:
                            if img_path and img_path.exists():
                                os.unlink(img_path)

                        # Falls back for a failed render and a refused upload
                        # alike. Attach Files can be missing on a channel that
                        # takes embeds perfectly well, and that reads as a broken
                        # report rather than as one missing permission.
                        if not sent:
                            logger.info(f"Falling back to embed report for {club.club_name}")
                            daily_reports = self.report_generator.create_daily_report(
                                club.club_name, effective_quota, status_summary, bombs_data, current_date,
                                rank_data=rank_data, quota_period=club.quota_period,
                                club_timezone=club.timezone,
                                style=report_style,
                                days_mode=behind.mode,
                            )
                            for i, embed in enumerate(daily_reports):
                                await _send(report_channel, club.club_name,
                                            "the daily report", embed=embed,
                                            **(lead if i == 0 else {}))
                    else:
                        daily_reports = self.report_generator.create_daily_report(
                            club.club_name, effective_quota, status_summary, bombs_data, current_date,
                            rank_data=rank_data, quota_period=club.quota_period,
                            club_timezone=club.timezone,
                            style=report_style,
                            days_mode=behind.mode,
                        )
                        for i, embed in enumerate(daily_reports):
                            await _send(report_channel, club.club_name,
                                        "the daily report", embed=embed,
                                        **(lead if i == 0 else {}))
                        logger.info(f"✅ Daily report sent for {club.club_name} ({len(daily_reports)} embed(s))")

                    if deactivated_bombs:
                        deactivation_embeds = self.report_generator.create_bomb_deactivation_report(
                            club.club_name, deactivated_bombs
                        )
                        for embed in deactivation_embeds:
                            await _send(report_channel, club.club_name,
                                        "the bomb deactivation report", embed=embed)
                        logger.info(f"✅ Bomb deactivation report sent for {club.club_name} ({len(deactivated_bombs)} member(s))")

                except Exception as e:
                    logger.error(f"❌ Error generating/sending daily report for {club.club_name}: {e}", exc_info=True)
                    error_embed = self.report_generator.create_error_report(
                        club.club_name,
                        f"Failed to generate daily report: {str(e)}"
                    )
                    await _send(report_channel, club.club_name,
                                "the report-failure notice", embed=error_embed)

                # STEP 8: Send alerts to alert channel
                try:
                    if newly_activated_bombs:
                        bomb_data = []
                        for bomb in newly_activated_bombs:
                            member = await Member.get_by_id(bomb.member_id)
                            bomb_data.append({'bomb': bomb, 'member': member})

                        for embed in self.report_generator.create_bomb_activation_alert(
                                club.club_name, bomb_data, behind.trigger_reason(club.bomb_trigger_days)):
                            await _send(alert_channel, club.club_name,
                                        "the bomb activation alert", embed=embed)
                        logger.info(f"💣 Sent bomb activation alert for {club.club_name} ({len(bomb_data)} member(s))")

                    if members_to_kick:
                        for embed in self.report_generator.create_kick_alert(club.club_name, members_to_kick):
                            await _send(alert_channel, club.club_name,
                                        "the kick alert", embed=embed)
                        logger.info(f"🚨 Sent kick alert for {club.club_name} ({len(members_to_kick)} member(s))")

                except Exception as e:
                    logger.error(f"❌ Error sending alerts for {club.club_name}: {e}", exc_info=True)

                # STEP 9: Final summary
                logger.info("=" * 80)
                logger.info(f"✅ Daily check complete for {club.club_name}!")
                logger.info(f"   • Members updated: {updated_members}")
                logger.info(f"   • New members: {new_members}")
                logger.info(f"   • Bombs activated: {len(newly_activated_bombs)}")
                logger.info(f"   • Bombs deactivated: {len(deactivated_bombs)}")
                logger.info(f"   • Members to kick: {len(members_to_kick)}")
                logger.info("=" * 80)

                return "ok"

        except Exception as e:
            logger.error(f"Fatal error in daily check for {club.club_name}: {e}", exc_info=True)

            try:
                report_channel = self.bot.get_channel(club.report_channel_id)
                if report_channel:
                    error_embed = self.report_generator.create_error_report(
                        club.club_name,
                        f"Fatal error during daily check: {str(e)}"
                    )
                    await _send(report_channel, club.club_name,
                                "the fatal-error notice", embed=error_embed)
            except Exception:
                pass

            return "failed"

    @scrape_tick.before_loop
    async def before_scrape_tick(self):
        """Wait for bot to be ready before starting tasks"""
        await self.bot.wait_until_ready()
        await self._resume_unfinished()
        logger.info("Bot ready, per-minute scrape tick starting")