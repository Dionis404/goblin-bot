"""Тесты для jobs/tickets_weekly_notify.py: форматирование еженедельного отчёта."""
from unittest.mock import AsyncMock

import pytest

from jobs import tickets_weekly_notify as job
from jobs.tickets_weekly_notify import _display_name, format_report


def test_display_name_prefers_telegram_username():
    assert _display_name("ivan", "IvanGame", 1) == "@ivan"


def test_display_name_falls_back_to_game_username():
    assert _display_name(None, "IvanGame", 1) == "IvanGame"


def test_display_name_falls_back_to_farm_id():
    assert _display_name(None, None, 42) == "Ферма #42"


def test_format_report_empty():
    text = format_report([])
    assert "никто" in text.lower()


def test_format_report_sorted_lines():
    report = [
        {"display_name": "@ivan", "rank": 98, "tickets": 2550},
        {"display_name": "@petro", "rank": 610, "tickets": 900},
    ]
    text = format_report(report)
    assert "@ivan — 98 место — 2550 тикетов" in text
    assert "@petro — 610 место — 900 тикетов" in text


def test_display_name_escapes_game_username():
    assert _display_name(None, '<a href="x">Ivan</a>', 1) == '&lt;a href="x"&gt;Ivan&lt;/a&gt;'


@pytest.mark.asyncio
@pytest.mark.parametrize(("chat_id", "topic_id"), [("-100123", 42), ("-100456", None)])
async def test_report_uses_sunflowerland_topic_in_repost_group(monkeypatch, chat_id, topic_id):
    monkeypatch.setattr(job.config, "TICKETS_NOTIFY_CHAT_ID", chat_id)
    monkeypatch.setattr(job.config, "REPOST_CHAT_ID", -100123)
    monkeypatch.setattr(job.config, "REPOST_SUNFLOWERLAND_TOPIC_ID", 42)
    monkeypatch.setattr(job.bot_settings, "get_bool", AsyncMock(return_value=True))
    monkeypatch.setattr(job, "build_weekly_report", AsyncMock(return_value=[]))
    monkeypatch.setattr(job, "split_message", lambda _: ["first", "second"])
    bot = AsyncMock()

    await job.run_tickets_weekly_notify(bot)

    assert [call.args for call in bot.send_message.await_args_list] == [(chat_id, "first"), (chat_id, "second")]
    assert [call.kwargs["message_thread_id"] for call in bot.send_message.await_args_list] == [topic_id, topic_id]
