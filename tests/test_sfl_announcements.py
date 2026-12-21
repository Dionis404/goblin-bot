import json
from unittest.mock import AsyncMock

import pytest

from jobs import sfl_announcements as job


@pytest.mark.asyncio
async def test_publish_resumes_after_partial_send_and_skips_old_posts(monkeypatch):
    photo = {"contentType": "image/png"}
    feed = [{"id": post_id, "images": [photo]} for post_id in ("11", "10")]
    fetch = AsyncMock(side_effect=lambda: list(feed))
    post = f"{'Текст ' * 300}\n\nОригинал в Discord: https://discord.com\n\n#sunflowerland"
    translate = AsyncMock(return_value=post)
    send = AsyncMock(side_effect=[RuntimeError("Telegram unavailable"), None])
    settings = {
        "sfl_announcements:@channel": json.dumps(
            {"last_id": 10, "pending_id": 11, "text": post, "sent_parts": 1}
        )
    }

    async def get_setting(key):
        return settings.get(key)

    async def set_setting(key, value):
        settings[key] = value

    monkeypatch.setattr(job, "fetch_announcements", fetch)
    monkeypatch.setattr(job, "build_post", translate)
    monkeypatch.setattr(job, "send_part", send)
    monkeypatch.setattr(job.bot_settings, "get_str", get_setting)
    monkeypatch.setattr(job.bot_settings, "set_str", set_setting)

    with pytest.raises(RuntimeError, match="Telegram unavailable"):
        await job.publish_announcements(None, "@channel")
    await job.publish_announcements(None, "@channel")
    await job.publish_announcements(None, "@channel")

    translate.assert_not_awaited()
    assert [call.args[-1] for call in send.await_args_list] == [(), ()]
    assert send.await_args_list[0].args[-2] == send.await_args_list[1].args[-2]
    assert json.loads(settings["sfl_announcements:@channel"]) == {"last_id": 11}

    feed[:0] = [{"id": post_id, "images": []} for post_id in ("13", "12")]
    send.side_effect = None
    await job.publish_announcements(None, "@channel")
    assert [call.args[1]["id"] for call in translate.await_args_list] == ["12", "13"]


@pytest.mark.asyncio
async def test_long_announcement_publishes_all_content_as_one_rich_message(monkeypatch):
    images = [{"contentType": "image/png"}, {"contentType": "image/gif"}]
    post = f"{'Текст <3 ' * 200}\n\nОригинал в Discord: https://discord.com\n\n#sunflowerland"
    monkeypatch.setattr(job, "fetch_announcements", AsyncMock(return_value=[{"id": "11", "images": images}]))
    monkeypatch.setattr(job, "build_post", AsyncMock(return_value=post))
    monkeypatch.setattr(job.bot_settings, "get_str", AsyncMock(return_value=None))
    save_setting = AsyncMock()
    monkeypatch.setattr(job.bot_settings, "set_str", save_setting)
    monkeypatch.setattr(job, "download_image", AsyncMock(side_effect=[
        job.BufferedInputFile(b"photo", "one.png"),
        job.BufferedInputFile(b"gif", "two.gif"),
    ]))
    bot = AsyncMock()
    bot.return_value.chat.username = "URGSFL"
    mirror = AsyncMock()
    monkeypatch.setattr(job.config, "SUBSCRIBER_CHANNEL", "URGSFL")
    monkeypatch.setattr(job, "handle_channel_post", mirror)

    await job.publish_announcements(bot, "@channel")

    bot.assert_awaited_once()
    mirror.assert_awaited_once_with(bot.return_value)
    method = bot.await_args.args[0]
    assert method.__api_method__ == "sendRichMessage"
    payload = method.rich_message
    assert payload["html"].count("Текст &lt;3") == 200
    assert "#sunflowerland" in payload["html"]
    assert [entry["media"]["type"] for entry in payload["media"]] == ["photo", "animation"]
    assert json.loads(save_setting.await_args.args[1]) == {"last_id": 11}


@pytest.mark.asyncio
async def test_send_part_uploads_album_and_gif_as_telegram_media(monkeypatch):
    photo = {"contentType": "image/png"}
    animation = {"contentType": "image/gif"}
    bot = AsyncMock()
    bot.send_media_group.return_value = [object()]
    download = AsyncMock(side_effect=[
        job.BufferedInputFile(b"one", "one.png"),
        job.BufferedInputFile(b"two", "two.png"),
        job.BufferedInputFile(b"gif", "three.gif"),
    ])
    monkeypatch.setattr(job, "download_image", download)
    post = "Анонс\n\n#sunflowerland"
    for text, images in job.post_parts(post, [photo, photo, animation]):
        await job.send_part(bot, None, "@channel", text, images)

    media = bot.send_media_group.await_args.kwargs["media"]
    assert [item.media.filename for item in media] == ["one.png", "two.png"]
    assert media[0].caption == post
    assert bot.send_animation.await_args.args[1].filename == "three.gif"
    bot.send_message.assert_not_called()


@pytest.mark.parametrize("rich, title", [(False, "<b>Событие</b>"), (True, "<h3>Событие</h3>")])
def test_post_formatting_hides_source_url_behind_link(rich, title):
    source = "https://discord.com/channels/1/2/3"
    text = f"## Событие\n- **Приз** <100\n\nОригинал в Discord: {source}\n\n#sunflowerland"
    formatted = job.format_post(text, rich=rich)

    assert title in formatted
    assert "• <b>Приз</b> &lt;100" in formatted
    assert f'<a href="{source}">Источник</a>' in formatted
    assert formatted.count(source) == 1
    assert "#sunflowerland" in formatted
    if rich:
        assert "<h3>Событие</h3><p>• " in formatted
        assert '</p><p>&nbsp;</p><p><a href=' in formatted
    else:
        assert '\n\n<a href=' in formatted
