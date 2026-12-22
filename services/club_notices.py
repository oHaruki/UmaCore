"""Tell a club, once, that a channel it configured can't be used."""
import logging
from typing import Any, Dict, Optional, Set, Tuple

import discord

from config.database import db
from models import Club

logger = logging.getLogger(__name__)

LIVE_BOARD = 'live_board'
CHANNEL_NAME = 'channel_name'

WHAT = {
    LIVE_BOARD: "update the live board in",
    CHANNEL_NAME: "rename",
}

# already handled since startup, so a broken channel costs no query per tick
_checked: Set[Tuple] = set()


def _problem(bot, club: Club, kind: str, channel_id: int, outcome: Dict[str, Any]) -> Optional[str]:
    """The message for this outcome, or None if the club can't do anything about it."""
    status = outcome.get('status')
    if status == 'forbidden' and outcome.get('missing') and not outcome.get('timeout'):
        perms = ', '.join(outcome['missing'])
        return (f"⚠️ **{club.club_name}**: I can't {WHAT[kind]} <#{channel_id}>, I'm missing **{perms}** there.\n"
                f"Open Edit Channel → Permissions, add me and allow it. "
                f"I'll pick it up on the next update.")
    if status == 'not_cached':
        guild = bot.get_guild(club.guild_id)
        # an unavailable server has no channels cached, that's not a deleted channel
        if guild is None or guild.unavailable or not guild.channels:
            return None
        return (f"⚠️ **{club.club_name}**: I can't {WHAT[kind]} a channel you set up (ID {channel_id}). "
                f"It was deleted or I can't see it.\n"
                f"Pick another one in the settings on https://umacore.app or turn it off there.")
    return None


async def warn_once(bot, club: Club, kind: str, channel_id: int, outcome: Dict[str, Any]) -> bool:
    """Post the problem to the club's alert or report channel. True if it went out.

    At most once per channel every 30 days, across restarts.
    """
    key = (club.club_id, kind, channel_id)
    if key in _checked:
        return False
    try:
        text = _problem(bot, club, kind, channel_id, outcome)
        if not text:
            return False
        _checked.add(key)

        targets = [bot.get_channel(cid) for cid in (club.alert_channel_id, club.report_channel_id)
                   if cid and cid != channel_id]
        targets = [t for t in targets if t is not None]
        if not targets:
            return False

        claimed = await db.fetchval(
            """
            INSERT INTO club_notices (club_id, kind, channel_id) VALUES ($1, $2, $3)
            ON CONFLICT (club_id, kind, channel_id) DO UPDATE SET sent_at = NOW()
            WHERE club_notices.sent_at < NOW() - INTERVAL '30 days'
            RETURNING 1
            """,
            club.club_id, kind, channel_id,
        )
        if not claimed:
            return False

        for target in targets:
            try:
                await target.send(text)
                logger.info(f"Told {club.club_name} about a broken {kind} channel ({channel_id})")
                return True
            except discord.HTTPException:
                continue
    except Exception as e:
        logger.warning(f"club notice failed for {club.club_name}: {e}")
    return False
