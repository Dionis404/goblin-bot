"""Opt-in farm notification preferences; only the existing bound farmer can use them."""
from datetime import datetime, timedelta, timezone
from shared import db

CATEGORIES = {
    "crops": "🌻 Урожай", "fruit": "🍎 Фрукты", "greenhouse": "🌱 Теплица",
    "mining": "⛏ Ресурсы", "salt": "🧂 Соль", "honey": "🍯 Мёд",
    "animals": "🐄 Животные", "pets": "🐾 Питомцы", "flowers": "🌷 Цветы",
    "cooking": "🍳 Кухня", "compost": "🪱 Компост", "machine": "🚜 Crop Machine",
    "craft": "🛠 Крафт", "ferment": "🫙 Ферментация", "traps": "🦀 Ловушки",
    "cave": "🍄 Пещера", "obsidian": "💎 Обсидиан", "power": "⚡ Способности", "shrines": "🕯 Святыни",
    "deliveries": "📜 Выгодные доставки", "other": "🎁 Прочее",
    "daily": "🎁 Ежедневный сундук", "restock": "📦 Бесплатная поставка",
    "pet_food": "🐾 Кормление питомцев", "pet_fetch": "🐾 Добыча питомцев",
    "merchant": "🍄 Торговец пещеры", "chores": "📜 Выполненные задания",
    "bounties": "📜 Баунти", "fishing": "🎣 Рыбалка", "digging": "🏖 Раскопки",
    "weather": "🌦 Погода", "telegram_quest": "🎃 Пампкин Пит", "smart": "💡 Умные подсказки",

}
# Optional background events and petting do not crowd the initial notification feed.
ROUTINE_CATEGORIES = frozenset({"daily","restock","pet_food","pet_fetch","merchant","chores","bounties","fishing","digging","weather","smart"})
DEFAULT_CATEGORIES = tuple(k for k in CATEGORIES if k not in {"pets", "deliveries", "other", "power", "telegram_quest", "shrines"}|ROUTINE_CATEGORIES)


def quiet_until(now: datetime, offset: int, start: int | None, end: int | None):
    if start is None or end is None or start == end:
        return None
    local = now.astimezone(timezone(timedelta(minutes=offset)))
    minute = local.hour * 60 + local.minute
    inside = start <= minute < end if start < end else minute >= start or minute < end
    if not inside:
        return None
    stop = local.replace(hour=end // 60, minute=end % 60, second=0, microsecond=0)
    if stop <= local:
        stop += timedelta(days=1)
    return stop.astimezone(timezone.utc)


def next_quiet_window(now: datetime, offset: int, start: int | None, end: int | None):
    """Upcoming quiet interval in UTC, including schedules crossing midnight."""
    if start is None or end is None or start == end or quiet_until(now,offset,start,end):
        return None
    local=now.astimezone(timezone(timedelta(minutes=offset)))
    begin=local.replace(hour=start//60,minute=start%60,second=0,microsecond=0)
    if begin<=local:
        begin+=timedelta(days=1)
    finish=begin+timedelta(minutes=(end-start)%1440)
    return begin.astimezone(timezone.utc),finish.astimezone(timezone.utc)


def notification_diagnostics(row, now: datetime | None = None):
    """Only for the verified, bound subscriber. No farm data or event keys."""
    now = now or datetime.now(timezone.utc)
    def iso(value):
        return value.isoformat() if isinstance(value, datetime) else None
    quiet=quiet_until(now,row["utc_offset"],row["quiet_start"],row["quiet_end"])
    mode="disabled" if not row["enabled"] else "no_categories" if not row["categories"] and row.get("social_reminder_minute") is None else "quiet" if quiet else "active"
    return {"mode":mode,"quietUntil":iso(quiet),"lastCheckAt":iso(row.get("last_check_at")),
            "lastCheckStatus":row.get("last_check_status"),"lastSnapshotAt":iso(row.get("last_snapshot_at")),
            "nextCheckAt":iso(row.get("next_check_at")),"lastDeliveryAt":iso(row.get("last_delivery_at")),
            "lastDeliveryAttemptAt":iso(row.get("last_delivery_attempt_at")),
            "lastDeliveryStatus":row.get("last_delivery_status"),
            "lastDeliveryCategories":[c for c in (row.get("last_delivery_categories") or []) if c in CATEGORIES]}


def format_offset(value: int) -> str:
    return f"{'+' if value >= 0 else '-'}{abs(value)//60:02}:{abs(value)%60:02}"


def format_time(value: int) -> str:
    return f"{value//60:02}:{value%60:02}"


async def get_settings(telegram_id: int):
    p = await db.get_pool()
    return await p.fetchrow("""
        INSERT INTO goblin_farm_notifications(telegram_id, categories)
        SELECT telegram_id, $2::text[] FROM farmers WHERE telegram_id = $1
        ON CONFLICT (telegram_id) DO UPDATE SET telegram_id = EXCLUDED.telegram_id
        RETURNING *
    """, telegram_id, list(DEFAULT_CATEGORIES))


async def set_fast_mode(telegram_id: int, fast: bool):
    p = await db.get_pool()
    return await p.fetchrow("""
        UPDATE goblin_farm_notifications
        SET fast_mode=$2,revision=revision+1,next_check_at=now(),last_snapshot_at=NULL
        WHERE telegram_id=$1 RETURNING *
    """, telegram_id, fast)


async def set_enabled(telegram_id: int, enabled: bool):
    p = await db.get_pool()
    return await p.fetchrow("""
        UPDATE goblin_farm_notifications
        SET enabled=$2, revision=revision+1, next_check_at=now(),
            last_snapshot_at=NULL, notified=CASE WHEN enabled=$2 THEN notified ELSE '{}'::jsonb END
        WHERE telegram_id=$1 RETURNING *
    """, telegram_id, enabled)


async def toggle_category(telegram_id: int, category: str):
    if category not in CATEGORIES:
        return None
    p = await db.get_pool()
    return await p.fetchrow("""
        UPDATE goblin_farm_notifications SET
          categories=CASE WHEN $2=ANY(categories) THEN array_remove(categories,$2)
                          ELSE array_append(categories,$2) END,
          revision=revision+1, next_check_at=now(), last_snapshot_at=NULL
        WHERE telegram_id=$1 RETURNING *
    """, telegram_id, category)


async def set_categories(telegram_id: int, enabled: bool):
    p = await db.get_pool()
    return await p.fetchrow("""
        UPDATE goblin_farm_notifications SET categories=$2::text[],
          revision=revision+1,next_check_at=now(),last_snapshot_at=NULL
        WHERE telegram_id=$1 RETURNING *
    """, telegram_id, list(CATEGORIES) if enabled else [])


async def set_quiet(telegram_id: int, start: int | None, end: int | None, offset: int | None):
    p = await db.get_pool()
    return await p.fetchrow("""
        UPDATE goblin_farm_notifications SET quiet_start=$2, quiet_end=$3,
          utc_offset=COALESCE($4,utc_offset), revision=revision+1,next_check_at=now(),
          last_snapshot_at=NULL
        WHERE telegram_id=$1 RETURNING *
    """, telegram_id, start, end, offset)


async def save_preferences(telegram_id: int, value: dict):
    """Atomic Mini App save, guarded by auth-derived binding + optimistic revision."""
    p = await db.get_pool()
    return await p.fetchrow("""
        UPDATE goblin_farm_notifications
        SET enabled=$2, categories=$3::text[], utc_offset=$4,
            quiet_start=$5,quiet_end=$6,fast_mode=COALESCE($8,fast_mode),
            social_reminder_minute=CASE WHEN $9 THEN $10::smallint ELSE social_reminder_minute END,
            social_reminder_retry_at=CASE WHEN $9 THEN NULL ELSE social_reminder_retry_at END,revision=revision+1,
            next_check_at=now(),last_snapshot_at=NULL,
            notified=CASE WHEN enabled=$2 THEN notified ELSE '{}'::jsonb END
        WHERE telegram_id=$1 AND revision=$7 RETURNING *
    """, telegram_id,value["enabled"],value["categories"],value["utcOffset"],
        value["quietStart"],value["quietEnd"],value["revision"],value.get("fastMode"),
        "socialReminderMinute" in value,value.get("socialReminderMinute"))
