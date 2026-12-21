"""Приём постов канала @URGSFL через long-polling (channel_post), запись в telegram_posts и репост в темы чата.

Раньше эту работу делал вебхук на сайте goblincodex — он конфликтовал с polling
этого бота (TelegramConflictError), поэтому перенесён сюда.

Теперь посты канала репостятся в темы форума чата по хештегу:
  #yakkamon         → Yakkamon topic
  #goblincodex      → GoblinCodex topic
  #sunflowerland    → SunflowerLand topic
  несколько хештегов → приоритет: yakkamon > goblincodex > sunflowerland
  без хештега       → репост в тему SunflowerLand (fallback)
"""
import asyncio
import logging
import re

import httpx
from aiogram import F, Router
from aiogram.types import Message

from shared import config, telegram_posts

router = Router()
log = logging.getLogger(__name__)
_forward_lock = asyncio.Lock()
_forwarded_posts: dict[tuple[int, int], None] = {}

router.channel_post.filter(F.chat.username == config.SUBSCRIBER_CHANNEL)

# Порядок приоритета: первый совпавший хештег определяет тему
_HASHTAG_PRIORITY = ["yakkamon", "goblincodex", "sunflowerland"]
_HASHTAG_RE = re.compile(r"#(" + "|".join(_HASHTAG_PRIORITY) + r")\b", re.IGNORECASE)


async def _pin_message(bot, chat_id: int, message_id: int, message_thread_id: int | None):
    """Закрепить сообщение в чате/теме через raw Telegram API.

    aiogram 3.13 pin_chat_message не поддерживает message_thread_id,
    поэтому используем прямой HTTP-запрос.
    """
    api_base = config.TELEGRAM_API_BASE or "https://api.telegram.org"
    tg_url = f"{api_base}/bot{bot.token}/pinChatMessage"

    payload = {
        "chat_id": chat_id,
        "message_id": message_id,
    }
    if message_thread_id:
        payload["message_thread_id"] = message_thread_id

    proxy = config.TELEGRAM_PROXY or None

    async with httpx.AsyncClient(proxy=proxy) as client:
        await client.post(tg_url, json=payload)


def _resolve_topic(text: str) -> int | None:
    """
    Возвращает message_thread_id (topic_id) чата для репоста.
    Приоритет хештегов: yakkamon > goblincodex > sunflowerland.
    Если хештегов нет — fallback в тему SunflowerLand.
    """
    if config.REPOST_CHAT_ID is None:
        return None

    match = _HASHTAG_RE.search(text)
    if match:
        tag = match.group(1).lower()
        if tag == "yakkamon" and config.REPOST_YAKKAMON_TOPIC_ID:
            return config.REPOST_YAKKAMON_TOPIC_ID
        if tag == "goblincodex" and config.REPOST_GOBINCODEX_TOPIC_ID:
            return config.REPOST_GOBINCODEX_TOPIC_ID
        if tag == "sunflowerland" and config.REPOST_SUNFLOWERLAND_TOPIC_ID:
            return config.REPOST_SUNFLOWERLAND_TOPIC_ID
        # Хештег есть, но тема не настроена — игнорируем

    # Fallback — тема SunflowerLand
    return config.REPOST_SUNFLOWERLAND_TOPIC_ID


def _rich_text(value) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        return "".join(_rich_text(item) for item in value)
    if isinstance(value, dict):
        return _rich_text(value.get("text", value.get("alternative_text")))
    return ""


@router.channel_post()
async def handle_channel_post(message: Message):
    post_key = (message.chat.id, message.message_id)
    if post_key in _forwarded_posts:
        return
    # aiogram 3.13 сохраняет неизвестное поле Bot API в model_extra.
    blocks = (message.model_extra or {}).get("rich_message", {}).get("blocks", [])
    text = message.text or message.caption or "\n".join(
        line for block in blocks if (line := _rich_text(block.get("text")).strip())
    )
    text = text.strip()
    if not text:
        # Служебное сообщение без текста (например, смена фото канала) — пропускаем
        return

    link_preview_href = ""
    if message.link_preview_options and message.link_preview_options.url:
        link_preview_href = message.link_preview_options.url

    if telegram_posts.is_teletype_link(text, link_preview_href):
        return

    image_data = None
    image_content_type = None
    photo_id = message.photo[-1].file_id if message.photo else next(
        (block["photo"][-1]["file_id"] for block in blocks if block.get("photo")), None
    )
    if photo_id:
        try:
            buffer = await message.bot.download(photo_id)
            image_data = buffer.read()
            image_content_type = "image/jpeg"  # Telegram отдаёт фото как JPEG
        except Exception:
            log.exception("Не удалось скачать фото для поста %s", message.message_id)

    try:
        await telegram_posts.save_post(
            post_id=message.message_id,
            message_date=message.date,
            text=text,
            image_data=image_data,
            image_content_type=image_content_type,
        )
        log.info("Сохранён пост канала #%s (%s)", message.message_id, message.date)
    except Exception:
        log.exception("Ошибка сохранения поста канала #%s", message.message_id)

    # Репост в тему форума
    topic_id = _resolve_topic(text)
    if topic_id is None:
        log.warning("Репост пропущен: REPOST_CHAT_ID=%s, topic_id=%s", config.REPOST_CHAT_ID, topic_id)
        return

    try:
        async with _forward_lock:
            if post_key in _forwarded_posts:
                return
            fwd = await message.bot.forward_message(
                chat_id=config.REPOST_CHAT_ID,
                from_chat_id=message.chat.id,
                message_id=message.message_id,
                message_thread_id=topic_id,
            )
            # Публикация и channel_post могут передать одно и то же сообщение.
            _forwarded_posts[post_key] = None
            if len(_forwarded_posts) > 512:
                del _forwarded_posts[next(iter(_forwarded_posts))]
        # Закрепляем в теме (через raw API — aiogram не поддерживает message_thread_id)
        try:
            await _pin_message(message.bot, config.REPOST_CHAT_ID, fwd.message_id, topic_id)
            log.info("Репост поста #%s в тему %s (id=%s, закреплено)", message.message_id, topic_id, fwd.message_id)
        except Exception:
            log.warning("Не удалось закрепить репост поста #%s в теме %s", message.message_id, topic_id)
    except Exception:
        log.exception("Ошибка репоста поста #%s в тему %s", message.message_id, topic_id)
