"""The live board: one self-editing message per competition day, per club.

Aligned to uma.moe's own clock rather than the club's report time. A competition
day opens at 15:00 UTC, the board is posted then, edited as live figures arrive,
and gets one final edit with the finalized total once the day closes — so the
message left behind is an exact record of that day. Then a new one is posted.

**Display only.** Nothing here writes quota history, activates bombs or sends
DMs. Those belong to the daily report, which runs on the club's own schedule off
finalized data — counting an unfinished day would penalise people for a day that
has not happened yet.

Opt-in: a club is polled only once an admin sets a channel, so enabling this for
one club costs one call per LIVE_BOARD_REFRESH_MIN and none for a club without
a channel. A poll whose figures match the last one edits nothing.
"""
import json
import logging
from datetime import date, datetime, timezone
from typing import Any, Dict, List, Optional, Set, Tuple

import discord

from models import Club
from scrapers.umamoe_api_scraper import LiveSnapshot, MemberGain, UmaMoeAPIScraper
from scrapers.umamoe_bulk import Months
from utils.log_throttle import should_log
from utils.jst_calendar import SlotTarget, competition_day, resolve_live
from utils.permissions import (
    post_requirements, missing_channel_permissions, timeout_note,
    describe_channel_access, describe_channel_overwrites, resolution_fingerprint,
)
from services import embed_style

logger = logging.getLogger(__name__)

TOP_N = 10

#: What each club's board last showed, so a poll that lands between uma.moe's
#: own writes can skip re-sending an identical embed. In memory by choice: a
#: restart costs one redundant edit, which is cheaper than a column.
_last_shown: Dict[Any, tuple] = {}

#: The newest snapshot per club, so the dashboard's preview can show real
#: figures without another uma.moe call.
_last_snapshot: Dict[Any, LiveSnapshot] = {}

# One Discord message holds at most 6000 characters across all its embeds.
MESSAGE_BUDGET = 6000

QUOTA_TOKENS = ('quota', 'quota_left', 'quota_pct')


def last_snapshot(club_id) -> Optional[LiveSnapshot]:
    return _last_snapshot.get(club_id)


def _shown(club: Club, snap: LiveSnapshot) -> tuple:
    """Everything the board renders, so equal means an identical board.

    The figures are compared rather than ``as_of`` alone: uma.moe writes the
    member rows on their own schedule, and no single stamp is guaranteed to move
    when they do. The style is in here too, so a change on the dashboard shows
    up on the next poll.
    """
    style = embed_style.resolve(embed_style.LIVE, club)
    return (club.club_name, snap.jst_day, snap.as_of, snap.live_points,
            snap.live_rank, snap.monthly_rank, tuple(snap.gains),
            json.dumps(style, sort_keys=True))


def needs_quota(style: Dict[str, Any]) -> bool:
    """Whether anything on the board shows or filters by the daily quota."""
    return (embed_style.uses(style, *QUOTA_TOKENS)
            or any(b['who'] in embed_style.QUOTA_FILTERS for b in embed_style.blocks(style, 'list')))


async def daily_quota(club: Club, jst_day: date,
                      style: Optional[Dict[str, Any]] = None) -> Optional[int]:
    """The club's quota for one day, when its board shows quota figures.

    None when no line asks for one, so a club that never uses them costs no
    query. Never raises: a missing quota just leaves those tokens blank.
    """
    if style is None:
        style = embed_style.resolve(embed_style.LIVE, club)
    if not needs_quota(style):
        return None
    try:
        from models import QuotaRequirement
        from services.quota_calculator import PERIOD_DAYS
        quota = await QuotaRequirement.get_quota_for_date(club.club_id, competition_day(jst_day))
        return round(quota / PERIOD_DAYS.get(getattr(club, 'quota_period', 'daily'), 1))
    except Exception as e:
        logger.warning(f"Live board: no daily quota for {club.club_name}: {e}")
        return None


def _span(gain: MemberGain, comp: date, *, idle: bool = False) -> str:
    """What period a member's running total actually covers.

    Everyone present at the month's baseline is measured from it, so "total" is
    accurate for them. A mid-month joiner is measured from the day they arrived,
    which makes their figure look small beside a full month's — say which day it
    starts from rather than leave the two looking comparable.
    """
    slot = gain.joined_slot
    if not 1 <= slot < comp.day:
        return "this month" if idle else "total"
    since = comp.replace(day=slot)
    return f"since {since:%b} {since.day}"


def _split(lines: List[str], max_length: int = 1900) -> List[str]:
    """Chunk lines into blocks that fit an embed description.

    Chunks larger than the daily report's 1000 because these embeds share one
    message rather than being sent separately: a ~30-member roster then lands in
    a single block instead of being split across two, and the whole board still
    sits far inside the 6000-character per-message budget.
    """
    sections, current, length = [], [], 0
    for line in lines:
        if length + len(line) + 1 > max_length and current:
            sections.append("\n".join(current))
            current, length = [line], len(line) + 1
        else:
            current.append(line)
            length += len(line) + 1
    if current:
        sections.append("\n".join(current))
    return sections


_RACED_ORDER = {
    'gain': lambda g: -g.gained_today,
    'total': lambda g: -g.month_total,
    'name': lambda g: g.name.lower(),
}
_IDLE_ORDER = {
    'total': lambda g: -g.month_total,
    'name': lambda g: g.name.lower(),
}


def _member_values(g: MemberGain, pos: int, comp: date, *, idle: bool,
                   decimals: int, quota: Optional[int]) -> Dict[str, str]:
    """Every live-board token's text for one member line."""
    return {
        'name': g.name,
        'pos': str(pos),
        'gain': embed_style.signed(g.gained_today, decimals),
        'gain_full': embed_style.signed_full(g.gained_today),
        'total': embed_style.compact(g.month_total, decimals),
        'total_full': embed_style.full(g.month_total),
        'span': _span(g, comp, idle=idle),
        'quota': embed_style.compact(quota, decimals) if quota else embed_style.PLACEHOLDER,
        'quota_left': (embed_style.compact(max(0, quota - g.gained_today), decimals)
                       if quota else embed_style.PLACEHOLDER),
        'quota_pct': embed_style.percent(g.gained_today, quota),
    }


# Who an extra list picks, from the members whose day is counted.
_LIST_WHO = {
    'raced': lambda g, quota: g.gained_today > 0,
    'idle': lambda g, quota: g.gained_today <= 0,
    'all': lambda g, quota: True,
    'under_quota': lambda g, quota: bool(quota) and g.gained_today < quota,
    'met_quota': lambda g, quota: bool(quota) and g.gained_today >= quota,
}


def _summary_values(club: Club, snap: LiveSnapshot, comp: date, stamp: str,
                    decimals: int, quota: Optional[int]) -> Dict[str, str]:
    """Board-wide token values for the message, the note and extra fields."""
    counted = [g for g in snap.gains if not g.is_new]
    top = max(counted, key=lambda g: g.gained_today, default=None)
    has_top = top is not None and top.gained_today > 0
    return {
        'club': club.club_name,
        'date': f"{comp:%B} {comp.day}",
        'fans_today': embed_style.compact(snap.gained_today, decimals),
        'month_total': embed_style.compact(snap.live_points, decimals),
        'rank': f"#{snap.live_rank:,}" if snap.live_rank else embed_style.PLACEHOLDER,
        'members': str(len(snap.gains)),
        'raced': str(sum(1 for g in counted if g.gained_today > 0)),
        'idle': str(sum(1 for g in counted if g.gained_today <= 0)),
        'joined': str(len(snap.gains) - len(counted)),
        'quota': embed_style.compact(quota, decimals) if quota else embed_style.PLACEHOLDER,
        'top_name': top.name if has_top else embed_style.PLACEHOLDER,
        'top_gain': embed_style.signed(top.gained_today, decimals) if has_top else embed_style.PLACEHOLDER,
        'as_of': stamp,
    }


def _stamp(snap: LiveSnapshot) -> str:
    return snap.as_of.strftime("%H:%M UTC") if snap.as_of else "unknown"


def build_message(club: Club, snap: LiveSnapshot, *, style: Optional[Dict[str, Any]] = None,
                  quota: Optional[int] = None) -> Optional[str]:
    """The text above the board, e.g. a role ping. None when the club set none.

    Discord only pings when a message is posted, so this pings once per day
    when the board opens; the edits through the day keep it quiet.
    """
    if style is None:
        style = embed_style.resolve(embed_style.LIVE, club)
    if not style['message']:
        return None
    values = _summary_values(club, snap, competition_day(snap.jst_day), _stamp(snap),
                             style['decimals'], quota)
    return embed_style.render(style['message'], values).strip()[:2000] or None


def _section(embeds: List[discord.Embed], title: Optional[str], lines: List[str],
             colour: int, intro_suffix: str = "") -> None:
    """Append one list, split across embeds, with "(continued N)" titles."""
    for idx, section in enumerate(_split(lines)):
        embeds.append(discord.Embed(
            title=title if idx == 0 or title is None else f"{title} (continued {idx + 1})",
            description=section + intro_suffix if idx == 0 else section,
            colour=colour,
        ))


def build_embeds(club: Club, snap: LiveSnapshot, *, closed: bool = False,
                 style: Optional[Dict[str, Any]] = None,
                 quota: Optional[int] = None) -> List[discord.Embed]:
    """Render the board, mirroring the daily report's layout.

    Returns a list because a Discord message can carry up to 10 embeds — the same
    shape the daily report uses, except those are separate messages and these all
    live in the one message that gets edited.

    Every member is listed, split into "raced today" and "not yet", which parallels
    the report's on-track/behind split, plus "joined today" for members whose first
    day cannot be measured. A circle holds ~30 members, so the whole roster fits
    comfortably inside one message's 6000-character budget.

    ``style`` defaults to the club's own (see :mod:`services.embed_style`), and
    ``quota`` is the club's quota for one day, for the quota tokens.
    """
    if style is None:
        style = embed_style.resolve(embed_style.LIVE, club)
    decimals = style['decimals']

    def title(key: str, count: int) -> Optional[str]:
        return embed_style.render(style[key], {'club': club.club_name, 'count': str(count)}) or None

    # Emoji use deliberately mirrors create_daily_report: one conventional marker
    # per section header and none in the body. The live/closed distinction is
    # carried by the colour and the wording, not by a different icon.
    if closed:
        colour = embed_style.color(style, 'color_closed')
        blurb = ("This competition day has **closed**. Numbers are final.\n"
                 "The next day's board appears once Uma.moe publishes it — "
                 "usually within an hour or so.")
    else:
        colour = embed_style.color(style, 'color_open')
        blurb = "Updating through the day — **not final** until the day closes."

    stamp = _stamp(snap)
    # Members on their first day are pulled out before the raced/idle split. Their
    # slot mixes fans earned before and after they arrived, so both their figures
    # come out as 0 — which would otherwise park them among people who genuinely
    # haven't raced and read as a reprimand on the day they joined.
    fresh = [g for g in snap.gains if g.is_new]
    counted = [g for g in snap.gains if not g.is_new]
    raced = [g for g in counted if g.gained_today > 0]
    idle = [g for g in counted if g.gained_today <= 0]
    raced.sort(key=_RACED_ORDER[style['sort_raced']])
    idle.sort(key=_IDLE_ORDER[style['sort_idle']])
    fresh.sort(key=lambda g: g.name.lower())

    comp = competition_day(snap.jst_day)
    values = _summary_values(club, snap, comp, stamp, decimals, quota)
    description = f"**Competition day:** {comp:%B %d}\n{blurb}"
    note = embed_style.render(style['note'], values).strip()
    if note:
        description = f"{description}\n\n{note}"[:4096]

    # ---- summary -------------------------------------------------------------
    summary = discord.Embed(
        title=title('title', len(snap.gains)),
        description=description,
        colour=colour,
        timestamp=datetime.now(timezone.utc),
    )
    if style['thumbnail']:
        summary.set_thumbnail(url=style['thumbnail'])
    if style['image']:
        summary.set_image(url=style['image'])
    summary.add_field(name="Fans today",
                      value=f"**{embed_style.compact(snap.gained_today, decimals)}**", inline=True)

    if style['show_rank']:
        if snap.live_rank:
            delta = snap.rank_delta
            move = f" ({delta:+d})" if delta else ""
            summary.add_field(name="Rank", value=f"#{snap.live_rank:,}{move}", inline=True)
        else:
            # Uma.moe serves no live_rank until it starts publishing live data for a
            # newly opened competition month. Say so rather than silently dropping the
            # field, and don't substitute monthly_rank — measured across the 2026-08
            # rollover, the circle-level rank and point fields were still shifting by
            # hundreds of millions between reads.
            summary.add_field(name="Rank", value="— *not published yet*", inline=True)

    if style['show_month_total'] and snap.live_points:
        summary.add_field(name="Month total",
                          value=embed_style.compact(snap.live_points, decimals), inline=True)

    if style['show_summary']:
        tally = (f"**Total Members:** {len(snap.gains)}\n"
                 f"Raced today: {len(raced)}\n"
                 f"Not yet: {len(idle)}")
        if fresh:
            tally += f"\nJoined today: {len(fresh)} (not counted)"
        summary.add_field(name="📈 Summary", value=tally, inline=False)

    for block in embed_style.blocks(style, 'field'):
        name = embed_style.render(block['title'], values).strip()[:256]
        value = embed_style.render(block['text'], values).strip()[:1024]
        if name and value:
            summary.add_field(name=name, value=value, inline=block['inline'])

    footer = embed_style.render(style['footer'], {'club': club.club_name, 'as_of': stamp})
    if footer:
        summary.set_footer(text=footer)
    embeds = [summary]

    # ---- everyone who raced --------------------------------------------------
    if raced:
        lines = [embed_style.render(style['line_raced'], _member_values(
                     g, i, comp, idle=False, decimals=decimals, quota=quota))
                 for i, g in enumerate(raced, 1)]
        _section(embeds, title('title_raced', len(raced)), lines,
                 embed_style.color(style, 'color_raced'))

    # ---- everyone who hasn't -------------------------------------------------
    if idle and style['show_idle']:
        lines = [embed_style.render(style['line_idle'], _member_values(
                     g, i, comp, idle=True, decimals=decimals, quota=quota))
                 for i, g in enumerate(idle, 1)]
        _section(embeds, title('title_idle', len(idle)), lines,
                 embed_style.color(style, 'color_idle'))

    # ---- everyone who arrived today ------------------------------------------
    if fresh and style['show_joined']:
        lines = [embed_style.render(style['line_joined'], {'name': g.name}) for g in fresh]
        _section(embeds, title('title_joined', len(fresh)), lines,
                 embed_style.color(style, 'color_joined'),
                 intro_suffix=(
                     "\n\n_Not counted today._ Uma.moe records a whole day "
                     "per member and nothing about the moment they joined, so their "
                     "first day mixes fans earned before and after arriving. "
                     "They start counting tomorrow."
                 ))

    # ---- the club's own lists -------------------------------------------------
    for block in embed_style.blocks(style, 'list'):
        keep = _LIST_WHO[block['who']]
        members = sorted((g for g in counted if keep(g, quota)), key=_RACED_ORDER[block['order']])
        if block['limit']:
            members = members[:block['limit']]
        if not members:
            continue
        lines = [embed_style.render(block['line'], _member_values(
                     g, i, comp, idle=g.gained_today <= 0, decimals=decimals, quota=quota))
                 for i, g in enumerate(members, 1)]
        list_title = embed_style.render(block['title'], {'club': club.club_name,
                                                         'count': str(len(members))}) or None
        _section(embeds, list_title, lines, embed_style.color(block, 'color'))

    if not snap.gains:
        embeds.append(discord.Embed(
            title=title('title_raced', 0),
            description="_nobody has raced yet today_",
            colour=embed_style.color(style, 'color_idle'),
        ))

    embeds = embeds[:10]        # Discord allows at most 10 embeds per message

    # Long custom lines can push the board past one message's budget, which
    # Discord refuses outright. Drop whole sections from the end until it fits.
    while len(embeds) > 1 and sum(len(e) for e in embeds) > MESSAGE_BUDGET:
        dropped = embeds.pop()
        logger.warning(f"Live board for {club.club_name} is over Discord's message size; "
                       f"dropped {dropped.title!r}")
    return embeds


def build_embed(club: Club, snap: LiveSnapshot, *, closed: bool = False) -> discord.Embed:
    """The summary embed alone. Kept for callers that want a single embed."""
    return build_embeds(club, snap, closed=closed)[0]


async def _resolve_channel(bot, club: Club) -> Optional[discord.abc.Messageable]:
    channel = bot.get_channel(club.live_board_channel_id)
    if channel is None and should_log("live_channel", club.club_id, club.live_board_channel_id):
        logger.warning(
            f"Live board channel {club.live_board_channel_id} not found for "
            f"{club.club_name} — leaving it configured in case it is a cache miss"
        )
    return channel


def _refused(channel, club: Club, action: str,
             e: discord.Forbidden, outcome: Optional[Dict[str, Any]]) -> None:
    """Name the missing permission, in the log and in ``outcome``.

    Both readings come from the same place on purpose. "No permission to post
    the live board" is true and useless: View Channel, Send Messages and Embed
    Links can all produce it, and a working ``/my_status`` in the same channel
    looks like proof the bot can talk but proves nothing about any of the three.

    ``outcome`` is how that answer reaches the person who asked for the board
    rather than only the host's log file. :func:`post_forbidden_advice` turns
    what is recorded here into the line they act on.

    Never raises. This runs inside a failure handler, and a diagnostic that
    fails must not become the failure.
    """
    me = getattr(getattr(channel, 'guild', None), 'me', None)
    needs = post_requirements(channel)
    try:
        lacking = missing_channel_permissions(channel, me, *needs)
    except Exception:
        lacking = None
    timed_out = timeout_note(me)

    if outcome is not None:
        outcome.update(status="forbidden", code=e.code, detail=e.text,
                       missing=lacking, timeout=timed_out, channel=channel)

    if not should_log("live_refused", club.club_id, club.live_board_channel_id,
                      action, tuple(lacking or ()), bool(timed_out)):
        return

    where = f"{club.club_name} in channel {club.live_board_channel_id}"

    if timed_out:
        logger.error(
            f"❌ Can't {action} the live board for {where} — the bot is timed out "
            f"in this server, which masks every permission until it is lifted"
        )
        return

    if lacking:
        logger.error(
            f"❌ Can't {action} the live board for {where} — missing "
            f"{', '.join(lacking)}. Edit Channel → Permissions → add the bot → "
            f"allow {', '.join(lacking)}"
        )
        return

    # Everything the board needs reads as granted and Discord refused anyway.
    # Nothing about that is inferable from the symptom, so this is the case that
    # earns the full kit — including how the permission set was resolved, which
    # is what tells a user-installed app apart from a locked-down channel.
    try:
        logger.error(
            f"❌ Unexplained refusal to {action} the live board for {where} — "
            f"HTTP {e.status}, code {e.code}: {e.text} · "
            f"{describe_channel_access(channel, me, *needs)}"
        )
        logger.error(f"   overwrites — {describe_channel_overwrites(channel, me, *needs)}")
        logger.error(f"   resolution — {resolution_fingerprint(channel, me)}")
    except Exception as diag_err:
        logger.error(
            f"❌ Refused to {action} the live board for {where} "
            f"(HTTP {e.status}, code {e.code}) and the diagnostics failed too: {diag_err}"
        )


async def _post_new(bot, club: Club, snap: LiveSnapshot, *,
                    outcome: Optional[Dict[str, Any]] = None) -> bool:
    channel = await _resolve_channel(bot, club)
    if channel is None:
        if outcome is not None:
            outcome.update(status="not_cached")
        return False
    try:
        quota = await daily_quota(club, snap.jst_day)
        content = build_message(club, snap, quota=quota)
        extra = {'content': content, 'allowed_mentions': embed_style.MENTIONS} if content else {}
        msg = await channel.send(embeds=build_embeds(club, snap, quota=quota), **extra)
        await club.set_live_board_message(msg.id, snap.jst_day)
        _last_shown[club.club_id] = _shown(club, snap)
        logger.info(f"Live board opened for {club.club_name} (JST {snap.jst_day})")
        if outcome is not None:
            outcome.update(status="posted", channel=channel)
        return True
    except discord.Forbidden as e:
        _refused(channel, club, "post", e, outcome)
    except discord.HTTPException as e:
        logger.warning(f"Failed to post live board for {club.club_name}: {e}")
        if outcome is not None:
            outcome.update(status="http_error", code=e.code, detail=e.text,
                           channel=channel)
    return False


async def _edit_existing(bot, club: Club, snap: LiveSnapshot, *, closed: bool,
                         outcome: Optional[Dict[str, Any]] = None) -> str:
    """Edit the tracked message. Says which of three things happened.

    ``"edited"`` the message now shows the current figures
    ``"gone"``   it was deleted, so the caller should post a new one
    ``"failed"`` Discord refused or errored; the caller must NOT repost

    Three answers rather than the old "repost?" boolean, because "don't repost"
    was being read as "edited". A refused edit and a cache miss both returned
    True, so :func:`refresh` reported ``"edited"`` for a board that had not
    changed since yesterday and ``/live_refresh`` replied "Board edited in
    place." — the bot's most confident sentence for its least true one.
    """
    channel = await _resolve_channel(bot, club)
    if channel is None:
        if outcome is not None:
            outcome.update(status="not_cached")
        return "failed"                  # cache miss: don't repost over the old one
    try:
        msg = await channel.fetch_message(club.live_board_message_id)
        quota = await daily_quota(club, snap.jst_day)
        content = build_message(club, snap, quota=quota)
        # Only touch the text when there is some, or some to clear.
        extra = ({'content': content, 'allowed_mentions': embed_style.MENTIONS}
                 if content or getattr(msg, 'content', None) else {})
        await msg.edit(embeds=build_embeds(club, snap, closed=closed, quota=quota), **extra)
        _last_shown[club.club_id] = _shown(club, snap)
        if outcome is not None:
            outcome.update(status="edited", channel=channel)
        return "edited"
    except discord.NotFound:
        logger.info(f"Live board message for {club.club_name} was deleted — reposting")
        return "gone"
    except discord.Forbidden as e:
        _refused(channel, club, "edit", e, outcome)
        return "failed"
    except discord.HTTPException as e:
        logger.warning(f"Failed to edit live board for {club.club_name}: {e}")
        if outcome is not None:
            outcome.update(status="http_error", code=e.code, detail=e.text,
                           channel=channel)
        return "failed"


async def update_club(bot, club: Club, *, now_utc: Optional[datetime] = None) -> str:
    """Bring one club's board up to date. See :func:`refresh` for the detail."""
    status, _ = await refresh(bot, club, now_utc=now_utc)
    return status


async def refresh(bot, club: Club, *,
                  now_utc: Optional[datetime] = None,
                  outcome: Optional[Dict[str, Any]] = None,
                  skip_unchanged: bool = False,
                  prefetched: Optional[Months] = None,
                  ) -> Tuple[str, Optional[LiveSnapshot]]:
    """Bring one club's board up to date.

    Handles the three cases: no board yet, same day (edit), and the day having
    rolled over (final edit, then open a new one).

    A single fetch covers the rollover: after 15:00 UTC the response carries both
    the finalized total for the day that just closed and the opening figures for
    the new one.

    Returns one of:
        ``"posted"``   a new board was opened
        ``"edited"``   the existing board was updated in place
        ``"unchanged"`` uma.moe's figures have not moved; the board was left as is
        ``"no_data"``  uma.moe has nothing for this day yet; board left untouched
        ``"failed"``   the message could not be sent or edited

    Pass ``skip_unchanged`` to get ``"unchanged"`` instead of an edit that would
    rewrite the same embed — the scheduled tick does, because it polls faster
    than uma.moe writes. A person running ``/live_refresh`` does not: they asked
    for a refresh and an untouched message is a worse answer than a no-op edit.

    Paired with the snapshot it read, so a caller wanting the same figures for
    something else — the channel-name updater does — reuses this fetch instead of
    making a second identical call a moment later.

    Pass ``outcome`` — an empty dict — to learn *why* a ``"failed"`` failed:
    Discord's code and detail, and which permission is missing where we can name
    one. The hourly tick has no use for that and passes nothing; a command run by
    a person does, because "check the logs" is not an answer they can act on and
    the permission is nearly always the whole story. Feed it to
    :func:`~utils.permissions.post_forbidden_advice` to render.
    """
    target = resolve_live(now_utc)

    # The tracked board's day has ended. Close it out FIRST and independently of
    # whether the new day has any data yet, so the archived message is a complete
    # record and never sits there claiming to still be updating.
    if _due_to_close(club, target):
        if not await _close_out(bot, club, outcome=outcome, prefetched=prefetched):
            # Couldn't reach that day's final numbers. Leave the board exactly as
            # it is and retry next cycle rather than abandoning it half-finished.
            return "no_data", None

    snap = await UmaMoeAPIScraper(club.circle_id, now_utc=now_utc,
                                  prefetched=prefetched).fetch_live()
    if snap is None:
        return "no_data", None
    _last_snapshot[club.club_id] = snap

    if not club.live_board_message_id or not club.live_board_day:
        return ("posted" if await _post_new(bot, club, snap, outcome=outcome)
                else "failed"), snap

    # Same day, same figures: nothing uma.moe wrote since the last poll changes
    # what the board shows. The snapshot still goes back to the caller — channel
    # names want it either way.
    if skip_unchanged and _last_shown.get(club.club_id) == _shown(club, snap):
        return "unchanged", snap

    edited = await _edit_existing(bot, club, snap, closed=False, outcome=outcome)
    if edited == "edited":
        return "edited", snap
    if edited == "failed":
        # Refused, errored, or the channel isn't cached. Reposting would either
        # be refused in turn or leave two boards for the same day.
        return "failed", snap
    return ("posted" if await _post_new(bot, club, snap, outcome=outcome)
            else "failed"), snap


def _midday_utc(jst_day: date) -> datetime:
    """A UTC moment that falls inside the given JST day.

    JST day D runs (D-1) 15:00 UTC -> D 15:00 UTC, so 03:00 UTC on D is always
    within it. Used to resolve a past day's slot without duplicating the mapping.
    """
    return datetime(jst_day.year, jst_day.month, jst_day.day, 3, 0, tzinfo=timezone.utc)


def _due_to_close(club: Club, target: SlotTarget) -> bool:
    """Whether the tracked board belongs to a day that has ended."""
    return bool(club.live_board_message_id and club.live_board_day
                and club.live_board_day != target.jst_day)


def months_needed(club: Club, now_utc: Optional[datetime] = None) -> Set[Tuple[int, int]]:
    """The ``(year, month)`` data :func:`refresh` will read, for fetching ahead."""
    target = resolve_live(now_utc)
    months = {(target.year, target.month)}
    if _due_to_close(club, target):
        closing = resolve_live(_midday_utc(club.live_board_day))
        months.add((closing.year, closing.month))
    return months


async def _close_out(bot, club: Club, *,
                     outcome: Optional[Dict[str, Any]] = None,
                     prefetched: Optional[Months] = None) -> bool:
    """Finalise the tracked board and release it, so the next run opens a new one.

    Fetches the closing day's *own* slot rather than reusing the current one: the
    live fetch describes the day now in progress, and reusing it left the archived
    message with an empty roster — 'Total Members: 0' on a day that had 29 people
    racing. The archived board is meant to be that day's record, so it has to carry
    that day's numbers.
    """
    closing_day = club.live_board_day
    finished = await UmaMoeAPIScraper(
        club.circle_id, now_utc=_midday_utc(closing_day), prefetched=prefetched
    ).fetch_live()

    if finished is None:
        logger.warning(
            f"Could not fetch final figures for {club.club_name} JST {closing_day}; "
            f"leaving the board untouched and retrying next cycle"
        )
        return False

    closing = LiveSnapshot(
        circle_id=finished.circle_id,
        jst_day=closing_day,
        as_of=finished.as_of,
        # The day has closed, so its slot now holds the finalized totals and its
        # gains are final. monthly_point/yesterday_points bracket the day.
        live_points=finished.monthly_point,
        live_rank=finished.monthly_rank,
        monthly_point=finished.yesterday_points,
        monthly_rank=finished.monthly_rank,
        gains=finished.gains,
    )
    await _edit_existing(bot, club, closing, closed=True, outcome=outcome)
    logger.info(
        f"Live board closed for {club.club_name} "
        f"(JST {closing_day}, {len(finished.gains)} members recorded)"
    )

    # Release it: the message belongs to a finished day, so the next successful
    # fetch opens a fresh board rather than overwriting the archive.
    await club.set_live_board_message(None, None)
    return True
