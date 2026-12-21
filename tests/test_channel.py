from io import BytesIO
from unittest.mock import AsyncMock

import pytest
from aiogram.types import Message

from bot import channel


@pytest.mark.asyncio
async def test_channel_post_forwards_rich_message_to_topic(monkeypatch):
    bot = AsyncMock()
    bot.download.return_value = BytesIO(b"photo")
    bot.forward_message.return_value.message_id = 900
    save = AsyncMock()
    pin = AsyncMock()
    monkeypatch.setattr(channel.telegram_posts, "save_post", save)
    monkeypatch.setattr(channel, "_pin_message", pin)
    monkeypatch.setattr(channel, "_forwarded_posts", {})
    monkeypatch.setattr(channel.config, "REPOST_CHAT_ID", -10012345)
    monkeypatch.setattr(channel.config, "REPOST_SUNFLOWERLAND_TOPIC_ID", 42)
    message = Message.model_validate(
        {
            "message_id": 2321,
            "date": 1797859200,
            "chat": {"id": -10098765, "type": "channel", "username": "URGSFL"},
            "rich_message": {
                "blocks": [
                    {"type": "photo", "photo": [{"file_id": "small"}, {"file_id": "large"}]},
                    {"type": "heading", "text": "Анонс"},
                    {"type": "paragraph", "text": [{"type": "hashtag", "text": "#sunflowerland"}]},
                ]
            },
        },
        context={"bot": bot},
    )
    await channel.handle_channel_post(message)
    await channel.handle_channel_post(message)

    bot.download.assert_awaited_once_with("large")
    assert save.await_args.kwargs["text"] == "Анонс\n#sunflowerland"
    assert save.await_args.kwargs["image_data"] == b"photo"
    bot.forward_message.assert_awaited_once_with(
        chat_id=-10012345, from_chat_id=-10098765, message_id=2321, message_thread_id=42
    )
    pin.assert_awaited_once_with(bot, -10012345, 900, 42)
