"""Тесты управления рассылкой о релизах и дедупликации отправки."""
from unittest.mock import AsyncMock, patch

import pytest

from jobs.game_update_notify import SETTING_KEY, bot_settings, check_and_notify, game_updates


@pytest.fixture(autouse=True)
def notify_enabled(monkeypatch):
    get_bool = AsyncMock(return_value=True)
    monkeypatch.setattr(bot_settings, "get_bool", get_bool)
    return get_bool


@pytest.mark.asyncio
async def test_no_chat_id_configured_skips_send(monkeypatch):
    import jobs.game_update_notify as job
    monkeypatch.setattr(job.config, "GAME_UPDATE_NOTIFY_CHAT_ID", None)

    bot = AsyncMock()
    result = await check_and_notify(bot)

    assert result == {"sent": False, "reason": "no_chat_id"}
    bot.send_message.assert_not_called()


async def test_disabled_notifications_skip_release_check(monkeypatch, notify_enabled):
    import jobs.game_update_notify as job

    monkeypatch.setattr(job.config, "GAME_UPDATE_NOTIFY_CHAT_ID", "-100200")
    notify_enabled.return_value = False
    fetch = AsyncMock()
    monkeypatch.setattr(game_updates, "fetch_latest_release", fetch)
    bot = AsyncMock()

    assert await check_and_notify(bot) == {"sent": False, "reason": "disabled"}
    notify_enabled.assert_awaited_once_with(SETTING_KEY, default=True)
    fetch.assert_not_awaited()
    bot.send_message.assert_not_awaited()


async def test_disabling_during_preparation_skips_send(monkeypatch, notify_enabled):
    import jobs.game_update_notify as job

    monkeypatch.setattr(job.config, "GAME_UPDATE_NOTIFY_CHAT_ID", "-100200")
    notify_enabled.side_effect = [True, False]
    release = {"name": "v1", "url": "https://example.com/v1"}
    monkeypatch.setattr(game_updates, "fetch_latest_release", AsyncMock(return_value=release))
    monkeypatch.setattr(bot_settings, "get_str", AsyncMock(return_value=None))
    mark_sent = AsyncMock()
    monkeypatch.setattr(bot_settings, "set_str", mark_sent)
    monkeypatch.setattr(job, "_get_message", AsyncMock(return_value="text"))
    bot = AsyncMock()

    assert await check_and_notify(bot) == {"sent": False, "reason": "disabled"}
    bot.send_message.assert_not_awaited()
    mark_sent.assert_not_awaited()


@pytest.mark.asyncio
async def test_new_release_is_sent_and_recorded(monkeypatch):
    import jobs.game_update_notify as job
    monkeypatch.setattr(job.config, "GAME_UPDATE_NOTIFY_CHAT_ID", "-100200")

    release = {"name": "v1.2.3", "url": "https://example.com/v1.2.3", "raw_body": ""}
    bot = AsyncMock()

    with patch("jobs.game_update_notify.game_updates.fetch_latest_release", AsyncMock(return_value=release)), \
         patch("jobs.game_update_notify.game_updates.build_update_message", AsyncMock(return_value="text")), \
         patch("jobs.game_update_notify.bot_settings.get_str", AsyncMock(return_value=None)), \
         patch("jobs.game_update_notify.bot_settings.set_str", AsyncMock()) as mock_set:
        result = await check_and_notify(bot)

    bot.send_message.assert_awaited_once_with("-100200", "text", message_thread_id=None)
    mock_set.assert_awaited_once_with("game_update_last_sent_url", release["url"])
    assert result == {"sent": True, "release": "v1.2.3"}


@pytest.mark.asyncio
async def test_same_release_as_last_sent_is_skipped(monkeypatch):
    import jobs.game_update_notify as job
    monkeypatch.setattr(job.config, "GAME_UPDATE_NOTIFY_CHAT_ID", "-100200")

    release = {"name": "v1.2.3", "url": "https://example.com/v1.2.3", "raw_body": ""}
    bot = AsyncMock()

    with patch("jobs.game_update_notify.game_updates.fetch_latest_release", AsyncMock(return_value=release)), \
         patch("jobs.game_update_notify.bot_settings.get_str", AsyncMock(return_value=release["url"])):
        result = await check_and_notify(bot)

    bot.send_message.assert_not_called()
    assert result == {"sent": False, "reason": "already_sent"}


@pytest.mark.asyncio
async def test_no_releases_in_feed_is_skipped(monkeypatch):
    import jobs.game_update_notify as job
    from shared.game_updates import NoReleasesFound

    monkeypatch.setattr(job.config, "GAME_UPDATE_NOTIFY_CHAT_ID", "-100200")
    bot = AsyncMock()

    with patch(
        "jobs.game_update_notify.game_updates.fetch_latest_release",
        AsyncMock(side_effect=NoReleasesFound()),
    ):
        result = await check_and_notify(bot)

    bot.send_message.assert_not_called()
    assert result == {"sent": False, "reason": "no_releases"}


def _bad_request():
    from aiogram.exceptions import TelegramBadRequest
    from aiogram.methods import SendMessage

    return TelegramBadRequest(
        method=SendMessage(chat_id=1, text="x"), message="Bad Request: can't parse entities"
    )


@pytest.mark.asyncio
async def test_bad_html_falls_back_to_plain_text_and_marks_sent(monkeypatch):
    import jobs.game_update_notify as job
    monkeypatch.setattr(job.config, "GAME_UPDATE_NOTIFY_CHAT_ID", "-100200")
    job._message_cache.clear()

    release = {"name": "v1", "url": "https://example.com/v1", "raw_body": ""}
    bot = AsyncMock()
    bot.send_message.side_effect = [_bad_request(), None]

    with patch("jobs.game_update_notify.game_updates.fetch_latest_release", AsyncMock(return_value=release)), \
         patch("jobs.game_update_notify.game_updates.build_update_message",
               AsyncMock(return_value="a &lt;b&gt;")), \
         patch("jobs.game_update_notify.bot_settings.get_str", AsyncMock(return_value=None)), \
         patch("jobs.game_update_notify.bot_settings.set_str", AsyncMock()) as mock_set:
        result = await check_and_notify(bot)

    assert bot.send_message.await_args_list[1].args == ("-100200", "a <b>")
    assert bot.send_message.await_args_list[1].kwargs == {"parse_mode": None, "message_thread_id": None}
    mock_set.assert_awaited_once_with("game_update_last_sent_url", release["url"])
    assert result["sent"] is True


@pytest.mark.asyncio
async def test_unsendable_release_is_still_marked_to_stop_retry_loop(monkeypatch):
    import jobs.game_update_notify as job
    monkeypatch.setattr(job.config, "GAME_UPDATE_NOTIFY_CHAT_ID", "-100200")
    job._message_cache.clear()

    release = {"name": "v1", "url": "https://example.com/v1", "raw_body": ""}
    bot = AsyncMock()
    bot.send_message.side_effect = [_bad_request(), _bad_request()]

    with patch("jobs.game_update_notify.game_updates.fetch_latest_release", AsyncMock(return_value=release)), \
         patch("jobs.game_update_notify.game_updates.build_update_message", AsyncMock(return_value="x")), \
         patch("jobs.game_update_notify.bot_settings.get_str", AsyncMock(return_value=None)), \
         patch("jobs.game_update_notify.bot_settings.set_str", AsyncMock()) as mock_set:
        await check_and_notify(bot)

    mock_set.assert_awaited_once_with("game_update_last_sent_url", release["url"])


@pytest.mark.asyncio
async def test_translation_is_not_repeated_when_send_fails_with_network_error(monkeypatch):
    import jobs.game_update_notify as job
    monkeypatch.setattr(job.config, "GAME_UPDATE_NOTIFY_CHAT_ID", "-100200")
    job._message_cache.clear()

    release = {"name": "v1", "url": "https://example.com/v1", "raw_body": ""}
    bot = AsyncMock()
    bot.send_message.side_effect = [ConnectionError("down"), None]
    build = AsyncMock(return_value="text")

    with patch("jobs.game_update_notify.game_updates.fetch_latest_release", AsyncMock(return_value=release)), \
         patch("jobs.game_update_notify.game_updates.build_update_message", build), \
         patch("jobs.game_update_notify.bot_settings.get_str", AsyncMock(return_value=None)), \
         patch("jobs.game_update_notify.bot_settings.set_str", AsyncMock()):
        with pytest.raises(ConnectionError):
            await check_and_notify(bot)
        await check_and_notify(bot)

    build.assert_awaited_once()  # платный AI-перевод — один раз
