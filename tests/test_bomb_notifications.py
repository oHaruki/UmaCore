"""Tests for the DM a member gets when their bomb goes off."""
import asyncio
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from services import notification_service
from services.notification_service import NotificationService


@pytest.fixture
def send(monkeypatch):
    """Run one bomb DM and return the embed sent, or None if nothing went out."""
    def run(days_remaining, deficit_surplus, has_history=True):
        history = SimpleNamespace(deficit_surplus=deficit_surplus, days_behind=3) if has_history else None
        monkeypatch.setattr(notification_service, "Member", SimpleNamespace(
            get_by_id=AsyncMock(return_value=SimpleNamespace(member_id="m", trainer_name="Alpha"))))
        monkeypatch.setattr(notification_service, "UserLink", SimpleNamespace(
            get_all_with_bomb_notifications=AsyncMock(
                return_value=[SimpleNamespace(member_id="m", discord_user_id=1)])))
        monkeypatch.setattr(notification_service, "QuotaHistory", SimpleNamespace(
            get_latest_for_member=AsyncMock(return_value=history)))
        user = SimpleNamespace(send=AsyncMock())
        bot = Mock(fetch_user=AsyncMock(return_value=user))
        bomb = SimpleNamespace(member_id="m", days_remaining=days_remaining)
        asyncio.run(NotificationService(bot).send_bomb_notifications("TestClub", [bomb]))
        return user.send.call_args.kwargs["embed"] if user.send.called else None
    return run


def field(embed, name):
    return next(f.value for f in embed.fields if name in f.name)


def test_a_normal_bomb_spreads_the_deficit_over_the_days_left(send):
    embed = send(days_remaining=7, deficit_surplus=-7_000_001)
    assert "**7 days** to get back on track" in field(embed, "Countdown")
    assert "**7,000,001 more fans**" in field(embed, "What to do")
    assert "**1,000,001 extra fans/day**" in field(embed, "What to do")


def test_a_bomb_with_no_days_left_still_sends(send, caplog):
    with caplog.at_level(logging.ERROR):
        embed = send(days_remaining=0, deficit_surplus=-5_000_000)
    assert not caplog.records
    assert "**0 days** left" in field(embed, "Countdown")
    assert "**5,000,000 more fans**" in field(embed, "What to do")
    assert "fans/day" not in field(embed, "What to do")


@pytest.mark.parametrize("days_remaining", [0, 7])
@pytest.mark.parametrize("deficit_surplus", [0, 5_000_000])
def test_a_member_on_quota_gets_no_dm(send, days_remaining, deficit_surplus):
    assert send(days_remaining, deficit_surplus) is None


def test_a_member_without_history_gets_no_dm(send, caplog):
    with caplog.at_level(logging.ERROR):
        assert send(7, 0, has_history=False) is None
    assert not caplog.records
