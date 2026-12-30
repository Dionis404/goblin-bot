"""Public SFL notices from the collector's shared, cached snapshots.
No per-player farm requests; all switches default off. Never falls back to a
channel or to a different topic. A durable reservation prevents restart spam.
"""
import asyncio
import hashlib
import logging
import math
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from zoneinfo import ZoneInfo

import httpx
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError, TelegramRetryAfter

from shared import bot_settings, config, db
from shared.text import esc

log = logging.getLogger(__name__)
WEATHER_KEY = "group_weather_enabled"
ISLAND_KEY = "group_love_island_enabled"
SHOP_KEY = "group_love_shop_enabled"
INTERVAL_SEC = 60
MAX_AGE = timedelta(hours=3)
MOSCOW = ZoneInfo("Europe/Moscow")
WEATHER = {
    "flood": ("🌊 Наводнение", "Замедляет восстановление ресурсов и производство мёда. Защита: Sandbag."),
    "tornado": ("🌪 Торнадо", "Может остановить часть производственных зданий. Защита: Balk."),
    "insectPlague": ("🐛 Нашествие насекомых", "Снижает урожай культур. Защита: Pest Smoker."),
    "greatFreeze": ("❄ Великая заморозка", "Может заблокировать часть грядок. Защита: Thaw Stone."),
    "heavyRains": ("🌧 Сильные дожди", "Влияют на урожай. Merino Wool Insulation помогает получить бонус."),
    "sunshower": ("🌦 Солнечный дождь", "Ускоряет рост культур. Shade Cloth и сезонный Guardian усиливают эффект."),
    "beeMigration": ("🐝 Миграция пчёл", "Ускоряет производство мёда. Wildflower Lure усиливает эффект."),
    "bountifulHarvest": ("🌾 Обильный урожай", "Дополнительный урожай культур; Guardian усиливает бонус."),
    "fishFrenzy": ("🎣 Рыбное безумие", "Дополнительная рыба за улов."),
    "doubleDelivery": ("📜 Двойные доставки", "Удвоенная награда за первую доставку каждому NPC за день UTC."),
    "fullMoon": ("🌕 Полнолуние", "Доступны события полнолуния."),
}
SPECIAL = {"doubleDelivery", "fullMoon"}


@dataclass(frozen=True)
class Notice:
    key: str
    text: str


def dt(raw):
    try:
        value = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        return value.astimezone(timezone.utc) if value.tzinfo else None
    except (AttributeError, TypeError, ValueError, OverflowError):
        return None


def fresh(raw, now):
    value = dt(raw)
    return value is not None and now - MAX_AGE <= value <= now + timedelta(minutes=2)


def time_text(value):
    return value.astimezone(MOSCOW).strftime("%d.%m, %H:%M МСК")


def duration_text(delta):
    minutes = max(1, math.ceil(delta.total_seconds() / 60))
    hours, remainder = divmod(minutes, 60)
    if hours:
        return f"{hours} ч" + (f" {remainder} мин" if remainder else "")
    return f"{minutes} мин"


def island_status(data, now):
    """Describe the next window, not the availability of the daily shop."""
    unknown = "Время следующего открытия пока неизвестно."
    if not fresh(data.get("taken_at"), now) or not isinstance(data.get("windows"), list):
        return unknown
    windows = []
    for window in data["windows"]:
        if not isinstance(window, dict):
            continue
        start, end = dt(window.get("opens_at")), dt(window.get("closes_at"))
        if start is not None and end is not None and start < end and end > now:
            windows.append((start, end))
    if not windows:
        return unknown
    start, end = min(windows)
    if start <= now < end:
        return f"🟢 Остров открыт! Закроется через {duration_text(end - now)} (в {time_text(end)})."
    return f"🔒 Остров закрыт. Откроется через {duration_text(start - now)} ({time_text(start)})."


def upcoming(start, end, now, advance):
    """Quiet mode: only send before the event; never catch up after it starts."""
    return start is not None and end is not None and end > start and start - advance <= now < start


def weather_notices(data, now):
    result = []
    if not isinstance(data, dict):
        return result
    events = data.get("events")
    if not isinstance(events, list):
        return result
    seen = set()
    for event in events:
        if not isinstance(event, dict):
            continue
        name = event.get("name")
        if not isinstance(name, str) or name not in WEATHER:
            continue
        start, end = dt(event.get("starts_at")), dt(event.get("ends_at"))
        if name in SPECIAL and start is not None and end is None:
            # The calendar-only global overlays cover a UTC day.
            if start != start.replace(hour=0, minute=0, second=0, microsecond=0):
                continue
            end = start + timedelta(days=1)
        elif event.get("weather") is not True:
            continue
        source = data.get("taken_at") if name in SPECIAL else data.get("weather_taken_at")
        if not fresh(source, now):
            continue
        if not upcoming(start, end, now, timedelta(hours=2)):
            continue
        key = f"weather:{name}:{int(start.timestamp())}:soon"
        if key in seen:
            continue
        seen.add(key)
        title, detail = WEATHER[name]
        scope = "\nПрогноз может отличаться в зависимости от острова." if name not in SPECIAL else ""
        result.append(Notice(key, f"<b>{title} — скоро!</b>\n\n{detail}\n"
                             f"Начало: {time_text(start)}\nДо: {time_text(end)}{scope}"))
    return result


def amount(raw):
    try:
        value = Decimal(str(raw))
        if not value.is_finite() or not Decimal("0.00000001") <= value <= 10**12:
            return None
        return format(value.normalize(), "f").replace(".", ",")
    except (InvalidOperation, ValueError):
        return None


def shop_lines(items):
    if not isinstance(items, list):
        return []
    lines = []
    for item in items[:20]:
        if not isinstance(item, dict) or not isinstance(item.get("name"), str):
            continue
        name = item["name"].strip()[:100]
        if not name or name == "Pet Egg" or not isinstance(item.get("cost"), dict):
            continue
        cost = item["cost"]
        parts = []
        values = cost.get("items")
        if isinstance(values, dict):
            for resource, raw in list(values.items())[:8]:
                if isinstance(resource, str) and (qty := amount(raw)):
                    parts.append(f"{qty} {esc(resource[:80])}")
        for field, label in (("coins", "монет"), ("sfl", "FLOWER"), ("flower", "FLOWER")):
            if qty := amount(cost.get(field)):
                parts.append(f"{qty} {label}")
        if parts:
            lines.append(f"• {esc(name)}: {', '.join(parts)}")
    return lines


def island_notices(data, now, *, openings=True, shop=True):
    if not isinstance(data, dict):
        return []
    result = []
    windows = data.get("windows")
    if openings and isinstance(windows, list) and fresh(data.get("taken_at"), now):
        seen = set()
        for window in windows:
            if not isinstance(window, dict):
                continue
            start, end = dt(window.get("opens_at")), dt(window.get("closes_at"))
            if not upcoming(start, end, now, timedelta(minutes=10)):
                continue
            key = f"love-island:opening:{int(start.timestamp())}:soon"
            if key in seen:
                continue
            seen.add(key)
            heading = f"💗 Остров любви откроется через {duration_text(start - now)}!"
            result.append(Notice(key, f"<b>{heading}</b>\n\n"
                                 f"Открытие: {time_text(start)}\nЗакрытие: {time_text(end)}"))
    rotation = data.get("shop")
    if shop and isinstance(rotation, dict) and rotation.get("date") == now.date().isoformat():
        captured = dt(rotation.get("taken_at"))
        if captured and captured.date() == now.date() and captured <= now + timedelta(minutes=2):
            lines = shop_lines(rotation.get("items"))
            if lines:
                # The rotation is valid for this UTC date; no historic catch-up.
                text = "<b>🛍 Остров любви: витрина дня</b>\n\n" + island_status(data, now) + "\n\n"
                for line in lines:
                    if len(text) + len(line) > 3500:
                        text += "\n• Остальные товары смотри в игре."
                        break
                    text += line + "\n"
                result.append(Notice(f"love-island:shop:{rotation['date']}", text.rstrip()))
    return result


def target():
    if config.REPOST_CHAT_ID is None or config.REPOST_CHAT_ID >= 0 or not config.REPOST_SUNFLOWERLAND_TOPIC_ID:
        return None
    return config.REPOST_CHAT_ID, config.REPOST_SUNFLOWERLAND_TOPIC_ID


async def deliver(bot, notice, destination, setting_key):
    # Include the destination in the durable key, and reserve only if the
    # administrator's switch is still on at the point of sending.
    chat, topic = destination
    token = hashlib.sha256(f"{chat}:{topic}:{notice.key}".encode()).hexdigest()
    key = f"group_game_notice:{token}"
    pool = await db.get_pool()
    reserved = await pool.fetchval(
        """INSERT INTO bot_settings (key, value)
           SELECT $1, 'reserved' WHERE EXISTS (
               SELECT 1 FROM bot_settings WHERE key = $2 AND value = 'true'
           )
           ON CONFLICT (key) DO NOTHING RETURNING key""", key, setting_key)
    if not reserved:
        return False
    try:
        await bot.send_message(chat, notice.text, message_thread_id=topic)
    except TelegramRetryAfter as exc:
        await pool.execute("DELETE FROM bot_settings WHERE key=$1 AND value='reserved'", key)
        log.warning("Group game notice rate limited (%s); retry after %s seconds", notice.key, exc.retry_after)
        raise
    except (TelegramBadRequest, TelegramForbiddenError):
        # Definitive rejection means nothing was delivered; retry a valid window.
        await pool.execute("DELETE FROM bot_settings WHERE key=$1 AND value='reserved'", key)
        log.warning("Group game notice rejected (%s); will retry", notice.key)
        return False
    except Exception:
        # A transport timeout may still have delivered the message. Keep the
        # reservation instead of sending duplicates after a restart.
        log.exception("Group game notice delivery uncertain (%s)", notice.key)
        return False
    await pool.execute("UPDATE bot_settings SET value='sent', updated_at=now() WHERE key=$1", key)
    return True


async def fetch(client, path):
    response = await client.get(config.GROUP_GAME_COLLECTOR_URL.rstrip("/") + path)
    response.raise_for_status()
    return response.json()


async def run_once(bot, client, now):
    destination = target()
    if not destination:
        return
    weather = await bot_settings.get_bool(WEATHER_KEY, default=False)
    island = await bot_settings.get_bool(ISLAND_KEY, default=False)
    shop = await bot_settings.get_bool(SHOP_KEY, default=False)
    if weather:
        try:
            data = await fetch(client, "/sfl/calendar/current")
            for notice in weather_notices(data, now):
                await deliver(bot, notice, destination, WEATHER_KEY)
        except TelegramRetryAfter:
            raise
        except Exception:
            log.exception("Group weather unavailable")
    if island or shop:
        try:
            data = await fetch(client, "/sfl/love-island/current")
            for notice in island_notices(data, now, openings=island, shop=shop):
                await deliver(bot, notice, destination, SHOP_KEY if notice.key.startswith("love-island:shop:") else ISLAND_KEY)
        except TelegramRetryAfter:
            raise
        except Exception:
            log.exception("Group Love Island data unavailable")


async def run_loop(bot):
    async with httpx.AsyncClient(timeout=10, trust_env=False) as client:
        while True:
            try:
                await run_once(bot, client, datetime.now(timezone.utc))
            except TelegramRetryAfter as exc:
                await asyncio.sleep(max(INTERVAL_SEC, exc.retry_after))
                continue
            except Exception:
                log.exception("Group game notification check failed")
            await asyncio.sleep(INTERVAL_SEC)
