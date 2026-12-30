"""Хэндлеры aiogram: приём ID фермы, подтверждение, запись в БД."""
import logging
from datetime import datetime, timezone

from aiogram import F, Router
from aiogram.filters import Command, CommandStart
from aiogram.types import CallbackQuery, Message

from bot import sfl_api
from bot.keyboards import confirm_keyboard, dispute_keyboard, menu_keyboard, unlink_keyboard
from bot.subscriber_notify import SETTING_KEY as SUBSCRIBER_NOTIFY_KEY
from shared import bot_settings, config, db, tickets_leaderboard
from shared.text import esc, split_message

router = Router()
log = logging.getLogger(__name__)

# Максимальный номер фермы — предел BIGINT в БД (farmers.farm_id BIGINT).
MAX_FARM_ID = 2**63 - 1

# Бот обрабатывает сообщения ТОЛЬКО в личке — в группах молчит
router.message.filter(F.chat.type == "private")

COMMUNITY_CHAT_URL = "https://t.me/+hSm5ZeGb7ohhYzhi"

# Тоггл уведомлений админу о каждой новой привязке фермы (/bind_notify).
# Владение фермой не проверяется, поэтому так админ быстро замечает
# подозрительные привязки и снимает их через /unlink.
BIND_NOTIFY_KEY = "bind_notify_enabled"


def _farm_access(farmer) -> bool:
    return config.farm_feature_allowed(farmer["farm_id"], farmer["telegram_id"])


def _is_admin(user_id: int) -> bool:
    return user_id in config.ADMIN_TELEGRAM_IDS


def _parse_farm_id(raw: str) -> int | None:
    """Номер фермы из текста или None, если это не валидный BIGINT > 0."""
    raw = raw.strip()
    if not raw.isdigit():
        return None
    farm_id = int(raw)
    if not 0 < farm_id <= MAX_FARM_ID:
        return None
    return farm_id


def _fmt_num(value, digits: int = 2) -> str:
    """Аккуратное форматирование чисел для вывода."""
    if value is None:
        return "—"
    return f"{value:,.{digits}f}".replace(",", " ")


@router.message(CommandStart())
async def cmd_start(message: Message):
    existing = await db.get_farmer_by_telegram(message.from_user.id)
    if existing:
        await message.answer(
            f"Ты уже привязал ферму <b>#{existing['farm_id']}</b> "
            f"(<b>{esc(existing['game_username'], empty='без ника')}</b>).\n"
            f"Изменить привязанную ферму нельзя.\n\n"
            + ("Открой «Моя ферма», чтобы посмотреть готовые ресурсы и настроить уведомления.\n" if _farm_access(existing) else "")
            + f"Отслеживание лидерборда тикетов — команда /tracking_lb.",
            reply_markup=menu_keyboard(existing["tickets_tracked"], _farm_access(existing)),
        )
        return

    await message.answer(
        "👋 Привет! Это бот сообщества <a href=\"https://t.me/URGSFL\">URG SunflowerLand</a>.\n\n"
        "Чтобы привязать свою ферму Sunflower Land, пришли мне "
        "<b>номер фермы</b> (например: <code>62559</code>).\n\n"
        "⚠️ Привязать можно только одну ферму, и <b>изменить её потом нельзя</b>.\n"
        "Если твою ферму уже привязал кто-то другой — всё равно пришли её номер, "
        "бот предложит сообщить админу.\n\n"
        "🔒 Ваши данные хранятся на сервере в России, не используются в коммерческих целях "
        "и предназначены исключительно для сайта <b>goblincodex.fun</b>."
    )


def _farm_taken_text(farm_id: int) -> str:
    return (
        f"⚠️ Ферма <b>#{farm_id}</b> уже привязана другим игроком.\n"
        f"Если это твоя ферма — нажми кнопку ниже, админ получит уведомление и разберётся."
    )


@router.message(F.text.regexp(r"^\s*\d+\s*$"))
async def handle_farm_id(message: Message):
    # Anti-spam: один пользователь не чаще, чем раз в N секунд — до любых
    # запросов в БД/API, чтобы флуд цифрами не нагружал ни то, ни другое.
    from bot.throttle import user_cooldown
    wait = user_cooldown.check(message.from_user.id)
    if wait > 0:
        await message.answer(
            f"⏳ Слишком часто. Подожди {int(wait) + 1} сек и попробуй снова."
        )
        return

    # Уже привязан?
    existing = await db.get_farmer_by_telegram(message.from_user.id)
    if existing:
        await message.answer(
            f"У тебя уже привязана ферма <b>#{existing['farm_id']}</b>. "
            f"Изменить её нельзя."
        )
        return

    farm_id = _parse_farm_id(message.text)
    if farm_id is None:
        await message.answer("❌ Это не похоже на номер фермы. Проверь и попробуй снова.")
        return

    # Ферма уже занята другим пользователем?
    if await db.get_farmer_by_farm(farm_id):
        await message.answer(_farm_taken_text(farm_id), reply_markup=dispute_keyboard(farm_id))
        return

    status_msg = await message.answer("🔍 Проверяю ферму…")
    try:
        farm = await sfl_api.fetch_farm(farm_id)
    except sfl_api.FarmNotFound:
        await status_msg.edit_text(
            f"❌ Ферма <b>#{farm_id}</b> не найдена. Проверь номер и попробуй снова."
        )
        return
    except sfl_api.RateLimited:
        await status_msg.edit_text(
            "⚠️ Сейчас слишком много запросов к игре. Попробуй через минуту."
        )
        return
    except Exception as e:
        log.exception("Ошибка запроса к SFL API")
        await status_msg.edit_text(
            "⚠️ Не удалось проверить ферму (ошибка соединения с игрой). "
            "Попробуй ещё раз через минуту."
        )
        return

    await status_msg.edit_text(
        f"Ферма <b>{farm_id}</b>\n"
        f"Ник <b>{esc(farm['username'], empty='без ника')}</b>\n\n"
        f"⚠️ <b>ВНИМАНИЕ!</b> Изменить номер фермы в будущем нельзя.\n"
        f"Добавляйте только свой номер фермы!\n\n"
        f"Это твоя ферма?",
        reply_markup=confirm_keyboard(farm_id),
    )


@router.callback_query(F.data.startswith("confirm:"))
async def confirm_farm(callback: CallbackQuery):
    farm_id = _parse_farm_id(callback.data.split(":", 1)[1])
    if farm_id is None:
        await callback.answer()
        return

    from bot.throttle import confirm_cooldown
    wait = confirm_cooldown.check(callback.from_user.id)
    if wait > 0:
        await callback.answer(f"Подожди {int(wait) + 1} сек", show_alert=False)
        return

    # Перепроверяем перед записью (могли привязать в другом чате)
    if await db.get_farmer_by_telegram(callback.from_user.id):
        await callback.message.edit_text("У тебя уже привязана ферма. Изменить нельзя.")
        await callback.answer()
        return

    # Дёргаем актуальные данные ещё раз — чтобы записать свежие XP/баланс
    try:
        farm = await sfl_api.fetch_farm(farm_id)
    except Exception:
        await callback.answer("Ошибка проверки фермы, попробуй снова", show_alert=True)
        return

    status = await db.insert_farmer(
        telegram_id=callback.from_user.id,
        telegram_username=callback.from_user.username,
        farm_id=farm_id,
        game_username=farm["username"],
        xp=farm["xp"],
        balance=farm["balance"],
        coins=farm["coins"],
        farm_url=farm["farm_url"],
    )

    if status == "ok":
        await callback.message.edit_text(
            f"✅ Готово! Ферма <b>#{farm_id}</b> "
            f"(<b>{esc(farm['username'], empty='без ника')}</b>) привязана к тебе.\n\n"
            f"Теперь ты в сообществе GoblinCodex 🎉\n\n"
            + ("Открой «Моя ферма», чтобы посмотреть готовые ресурсы и настроить уведомления.\n" if config.farm_feature_allowed(farm_id, callback.from_user.id) else "")
            + f"Отслеживание лидерборда тикетов — команда /tracking_lb.",
            reply_markup=menu_keyboard(tickets_tracked=False, farm_access=config.farm_feature_allowed(farm_id, callback.from_user.id)),
        )
        await _notify_admin_about_bind(callback, farm_id, farm["username"])
    elif status == "telegram_taken":
        await callback.message.edit_text("У тебя уже привязана ферма. Изменить нельзя.")
    elif status == "farm_taken":
        await callback.message.edit_text(
            _farm_taken_text(farm_id), reply_markup=dispute_keyboard(farm_id)
        )
    await callback.answer()


@router.callback_query(F.data.startswith("dispute:"))
async def dispute_farm(callback: CallbackQuery):
    """Жалоба "это моя ферма": админу сразу уходит карточка привязки с кнопками /unlink."""
    farm_id = _parse_farm_id(callback.data.split(":", 1)[1])
    if farm_id is None:
        await callback.answer()
        return

    if config.NOTIFY_ADMIN_TELEGRAM_ID is None:
        await callback.message.edit_text(
            f"Напиши, пожалуйста, в <a href=\"{COMMUNITY_CHAT_URL}\">чат сообщества</a> — "
            f"админ разберётся с фермой <b>#{farm_id}</b>."
        )
        await callback.answer()
        return

    from bot.throttle import dispute_cooldown
    wait = dispute_cooldown.check(callback.from_user.id)
    if wait > 0:
        await callback.answer(
            f"Жалоба уже отправлена. Повторно — через {int(wait) // 60 + 1} мин.", show_alert=True
        )
        return

    holder = await db.get_farmer_by_farm(farm_id)
    if holder is None:
        # Пока человек думал, привязку уже сняли — можно привязывать заново
        await callback.message.edit_text(
            f"Ферма <b>#{farm_id}</b> уже свободна — пришли её номер ещё раз, чтобы привязать."
        )
        await callback.answer()
        return

    user = callback.from_user
    who = f"@{esc(user.username)}" if user.username else esc(user.full_name)
    try:
        await callback.bot.send_message(
            config.NOTIFY_ADMIN_TELEGRAM_ID,
            f"🚩 <b>Жалоба на привязку фермы</b>\n"
            f"{who} (<code>{user.id}</code>) утверждает, что ферма <b>#{farm_id}</b> — его.\n\n"
            f"Сейчас привязана так:\n{_farmer_card(holder)}",
            reply_markup=unlink_keyboard(farm_id),
        )
    except Exception:
        log.exception("Не удалось отправить админу жалобу на ферму %s", farm_id)
        await callback.answer("Не получилось отправить жалобу, попробуй позже", show_alert=True)
        return

    await callback.message.edit_text(
        f"✅ Жалоба по ферме <b>#{farm_id}</b> отправлена админу.\n"
        f"Когда привязку проверят, сможешь привязать ферму заново."
    )
    await callback.answer()


async def _notify_admin_about_bind(callback: CallbackQuery, farm_id: int, game_username: str | None):
    """Сообщение админу о новой привязке (выключается /bind_notify off)."""
    if config.NOTIFY_ADMIN_TELEGRAM_ID is None:
        return
    try:
        if not await bot_settings.get_bool(BIND_NOTIFY_KEY, default=True):
            return
        user = callback.from_user
        who = f"@{esc(user.username)}" if user.username else esc(user.full_name)
        await callback.bot.send_message(
            config.NOTIFY_ADMIN_TELEGRAM_ID,
            f"🔗 {who} (<code>{user.id}</code>) привязал ферму <b>#{farm_id}</b> "
            f"({esc(game_username, empty='без ника')}).\n"
            f"Снять привязку: <code>/unlink {farm_id}</code>",
        )
    except Exception:
        log.exception("Не удалось уведомить админа о привязке фермы %s", farm_id)


@router.callback_query(F.data == "cancel")
async def cancel(callback: CallbackQuery):
    await callback.message.edit_text(
        "Окей, отменил. Пришли номер фермы заново, когда будешь готов."
    )
    await callback.answer()


@router.message(Command("refresh_lp"))
async def refresh_lp(message: Message):
    if message.from_user.id not in config.ADMIN_TELEGRAM_IDS:
        return

    if not config.LP_LEADERBOARD_ENABLED:
        await message.answer(
            "ℹ️ LP-лидерборд отключён (LP_LEADERBOARD_ENABLED=false) — "
            "фича заморожена до выноса в отдельный сервис."
        )
        return

    status_msg = await message.answer("🔄 Собираю лидерборд LP (может занять минуту)…")
    try:
        from jobs.lp_leaderboard import run_lp_leaderboard
        result = await run_lp_leaderboard()
    except Exception:
        log.exception("Ошибка обновления LP-лидерборда")
        await status_msg.edit_text("⚠️ Не удалось обновить лидерборд, смотри логи.")
        return

    await status_msg.edit_text(
        f"✅ Лидерборд обновлён.\n"
        f"Кошельков: <b>{result['wallets']}</b>\n"
        f"Блок: <code>{result['block']}</code>\n"
        f"TVL: <b>${result['total_tvl']:,.0f}</b>".replace(",", " ")
    )


@router.message(Command("refresh_farms"))
async def refresh_farms(message: Message):
    """Обновление данных фермеров переехало в sfl-collector — команда оставлена как пояснение."""
    if message.from_user.id not in config.ADMIN_TELEGRAM_IDS:
        return

    await message.answer(
        "ℹ️ Ручного обновления больше нет: данные фермеров сообщества "
        "(xp/balance/coins/ник + farm_cache) теперь обновляет <b>sfl-collector</b> "
        "из ночного дампа игры, раз в сутки."
    )


@router.message(Command("backfill_post_images"))
async def backfill_post_images(message: Message):
    if message.from_user.id not in config.ADMIN_TELEGRAM_IDS:
        return

    status_msg = await message.answer(
        "🔄 Восстанавливаю картинки старых постов (пришлю копии постов сюда же, может занять время)…"
    )
    try:
        from jobs.backfill_post_images import run_backfill
        result = await run_backfill(message.bot)
    except Exception:
        log.exception("Ошибка бэкфилла картинок постов")
        await status_msg.edit_text("⚠️ Не удалось выполнить бэкфилл, смотри логи.")
        return

    await status_msg.edit_text(
        f"✅ Бэкфилл завершён.\n"
        f"Восстановлено: <b>{result['restored']}</b>\n"
        f"Не удалось: <b>{result['failed']}</b>\n"
        f"Всего к обработке: <b>{result['total']}</b>"
    )


@router.message(Command("tickets_check"))
async def tickets_check(message: Message):
    """
    Сводка по tracked-фермерам из последних снэпшотов лидерборда тикетов.
    Сам сбор делает sfl-collector — ручной прогон отсюда упразднён, чтобы не
    плодить двойные снимки в top500_snapshots и лишние запросы к SFL API
    в обход общего лимита.
    """
    if message.from_user.id not in config.ADMIN_TELEGRAM_IDS:
        return

    status_msg = await message.answer("🔄 Собираю сводку по снэпшотам…")
    header = (
        "ℹ️ Лидерборд тикетов собирает <b>sfl-collector</b> — здесь только сводка "
        "по его последним снэпшотам.\n"
    )

    pool = await db.get_pool()
    now = datetime.now(timezone.utc)

    farmers = await tickets_leaderboard.get_tracked_farmers(pool)
    lines = [
        header,
        f"🎟 <b>Свежие снэпшоты ({len(farmers)} tracked-ферм):</b>",
    ]
    for farmer in farmers:
        snapshot = await tickets_leaderboard.get_latest_snapshot_before(
            pool, farmer["farm_id"], now
        )
        name = f"@{esc(farmer['telegram_username'])}" if farmer["telegram_username"] else f"#{farmer['farm_id']}"
        excluded_note = " ⛔ исключена (ранг слишком низкий)" if farmer["tickets_excluded"] else ""
        if snapshot is None:
            lines.append(
                f"{name} (#{farmer['farm_id']}) — нет снэпшота "
                f"(вне топ-{tickets_leaderboard.RANK_CUTOFF} или не найдена в API){excluded_note}"
            )
        else:
            age_min = int((now - snapshot["taken_at"]).total_seconds() // 60)
            lines.append(
                f"{name} (#{farmer['farm_id']}) — {snapshot['rank']} место, "
                f"{snapshot['tickets']} тикетов (снэпшот {age_min} мин назад){excluded_note}"
            )

    # Режем по строкам, а не text[:N] — обрезка посреди <b> ломала отправку
    first, *rest = split_message("\n".join(lines))
    await status_msg.edit_text(first)
    for chunk in rest:
        await message.answer(chunk)


@router.message(Command("tracked_top"))
async def cmd_tracked_top(message: Message):
    """
    Кто из tracked-фермеров сейчас в топ-500 лидерборда тикетов.
    Данные — из последнего почасового снэпшота top500_snapshots (собирает sfl-collector).
    """
    if not _is_admin(message.from_user.id):
        return

    pool = await db.get_pool()
    rows = await tickets_leaderboard.get_tracked_with_top500(pool)
    if not rows:
        await message.answer("Пока нет ни одной фермы с включённым отслеживанием тикетов.")
        return

    taken_at = rows[0]["top500_taken_at"]
    if taken_at:
        age_min = int((datetime.now(timezone.utc) - taken_at).total_seconds() // 60)
        snap_note = f"снэпшот топ-500 от {taken_at:%Y-%m-%d %H:%M} UTC ({age_min} мин назад)"
    else:
        snap_note = "снэпшотов топ-500 ещё нет"

    in_top = [r for r in rows if r["top500_rank"] is not None]
    lines = [
        f"🏆 <b>Tracked-фермеры в топ-500</b> ({snap_note})\n",
        f"В топ-500: <b>{len(in_top)}</b> из {len(rows)} tracked.\n",
    ]
    for r in rows:
        name = (
            f"@{esc(r['telegram_username'])}"
            if r["telegram_username"]
            else f"#{r['farm_id']}"
        )
        excluded_note = " ⛔" if r["tickets_excluded"] else ""
        if r["top500_rank"] is not None:
            lines.append(
                f"{name} (#{r['farm_id']}) — <b>#{r['top500_rank']}</b>, "
                f"{r['top500_tickets']} тикетов{excluded_note}"
            )
        else:
            lines.append(f"{name} (#{r['farm_id']}) — вне топ-500{excluded_note}")

    first, *rest = split_message("\n".join(lines))
    await message.answer(first)
    for chunk in rest:
        await message.answer(chunk)


def _tracking_status_text(farmer, enabled: bool) -> str:
    status = "включено ✅" if enabled else "выключено"
    return (
        f"🎟 Отслеживание лидерборда тикетов — ферма <b>#{farmer['farm_id']}</b>\n\n"
        f"Статус: <b>{status}</b>\n"
        f"Если ферма в топ-1200, место будет попадать в еженедельный отчёт в группе."
    )


async def _notify_admin_about_tracking(bot, user, farmer, enabled: bool):
    """Сообщение админу о включении/выключении отслеживания тикетов."""
    if config.NOTIFY_ADMIN_TELEGRAM_ID is None:
        return
    try:
        who = f"@{esc(user.username)}" if user.username else esc(user.full_name)
        action = "включил ✅" if enabled else "выключил ❌"
        await bot.send_message(
            config.NOTIFY_ADMIN_TELEGRAM_ID,
            f"🎟 {who} (<code>{user.id}</code>) {action} отслеживание тикетов — "
            f"ферма <b>#{farmer['farm_id']}</b> "
            f"({esc(farmer['game_username'], empty='без ника')}).",
        )
    except Exception:
        log.exception("Не удалось уведомить админа о смене отслеживания тикетов")


async def _set_tracking(bot, user, enabled: bool):
    """Общая логика для кнопки и команд /tracking_on|/tracking_off."""
    farmer = await db.get_farmer_by_telegram(user.id)
    if not farmer:
        return None
    pool = await db.get_pool()
    await tickets_leaderboard.set_tracking(pool, user.id, enabled)
    await _notify_admin_about_tracking(bot, user, farmer, enabled)
    return farmer


@router.message(Command("tracking_lb"))
async def cmd_tracking_lb(message: Message):
    farmer = await db.get_farmer_by_telegram(message.from_user.id)
    if not farmer:
        await message.answer(
            "У тебя ещё нет привязанной фермы. Пришли номер фермы, чтобы привязать её."
        )
        return

    await message.answer(
        _tracking_status_text(farmer, farmer["tickets_tracked"]),
        reply_markup=menu_keyboard(farmer["tickets_tracked"], _farm_access(farmer)),
    )


@router.message(Command("tracking_on"))
async def cmd_tracking_on(message: Message):
    farmer = await _set_tracking(message.bot, message.from_user, True)
    if not farmer:
        await message.answer(
            "У тебя ещё нет привязанной фермы. Пришли номер фермы, чтобы привязать её."
        )
        return
    await message.answer(
        _tracking_status_text(farmer, True), reply_markup=menu_keyboard(True, _farm_access(farmer))
    )


@router.message(Command("tracking_off"))
async def cmd_tracking_off(message: Message):
    farmer = await _set_tracking(message.bot, message.from_user, False)
    if not farmer:
        await message.answer(
            "У тебя ещё нет привязанной фермы. Пришли номер фермы, чтобы привязать её."
        )
        return
    await message.answer(
        _tracking_status_text(farmer, False), reply_markup=menu_keyboard(False, _farm_access(farmer))
    )


@router.callback_query(F.data.startswith("tickets_tracking:"))
async def toggle_tickets_tracking(callback: CallbackQuery):
    enabled = callback.data.split(":", 1)[1] == "on"
    farmer = await _set_tracking(callback.bot, callback.from_user, enabled)
    if not farmer:
        await callback.answer("Сначала привяжи ферму", show_alert=True)
        return

    await callback.message.edit_text(
        _tracking_status_text(farmer, enabled),
        reply_markup=menu_keyboard(enabled, _farm_access(farmer)),
    )
    await callback.answer()


@router.message(Command("subscriber_notify"))
async def subscriber_notify_toggle(message: Message):
    if config.NOTIFY_ADMIN_TELEGRAM_ID is None or message.from_user.id != config.NOTIFY_ADMIN_TELEGRAM_ID:
        return

    args = message.text.split(maxsplit=1)
    arg = args[1].strip().lower() if len(args) > 1 else ""

    if arg not in ("on", "off"):
        enabled = await bot_settings.get_bool(SUBSCRIBER_NOTIFY_KEY, default=True)
        await message.answer(
            f"Уведомления о подписке/отписке от @{config.SUBSCRIBER_CHANNEL}: "
            f"<b>{'включены' if enabled else 'выключены'}</b>.\n"
            f"Переключить: /subscriber_notify on|off"
        )
        return

    await bot_settings.set_bool(SUBSCRIBER_NOTIFY_KEY, arg == "on")
    await message.answer(
        f"{'✅ Включил' if arg == 'on' else '🔕 Выключил'} уведомления о подписке/отписке "
        f"от @{config.SUBSCRIBER_CHANNEL}."
    )


@router.message(Command("tickets_weekly_notify"))
async def tickets_weekly_notify_toggle(message: Message):
    """Вкл/выкл еженедельную рассылку отчёта по лидерборду тикетов в группу."""
    if message.from_user.id not in config.ADMIN_TELEGRAM_IDS:
        return

    from jobs.tickets_weekly_notify import SETTING_KEY as TICKETS_WEEKLY_NOTIFY_KEY

    args = message.text.split(maxsplit=1)
    arg = args[1].strip().lower() if len(args) > 1 else ""

    if arg not in ("on", "off"):
        enabled = await bot_settings.get_bool(TICKETS_WEEKLY_NOTIFY_KEY, default=True)
        await message.answer(
            f"Еженедельная рассылка отчёта по лидерборду тикетов в группу: "
            f"<b>{'включена' if enabled else 'выключена'}</b>.\n"
            f"Переключить: /tickets_weekly_notify on|off"
        )
        return

    await bot_settings.set_bool(TICKETS_WEEKLY_NOTIFY_KEY, arg == "on")
    await message.answer(
        f"{'✅ Включил' if arg == 'on' else '🔕 Выключил'} еженедельную рассылку отчёта "
        f"по лидерборду тикетов в группу."
    )


@router.message(Command("game_update_notify"))
async def game_update_notify_toggle(message: Message):
    """Управляет рассылкой о новых версиях Sunflower Land."""
    if not message.from_user or not _is_admin(message.from_user.id):
        return

    from jobs.game_update_notify import SETTING_KEY

    args = message.text.split(maxsplit=1)
    arg = args[1].strip().lower() if len(args) > 1 else ""

    if arg in ("on", "off"):
        enabled = arg == "on"
        await bot_settings.set_bool(SETTING_KEY, enabled)
    else:
        enabled = await bot_settings.get_bool(SETTING_KEY, default=True)

    status = "включены" if enabled else "выключены"
    reply = f"Уведомления о новых версиях Sunflower Land <b>{status}</b>."
    if enabled and config.GAME_UPDATE_NOTIFY_CHAT_ID is None:
        reply += "\nДля отправки нужно настроить чат рассылки."
    if arg not in ("on", "off"):
        reply += "\nНастройка меняется командой /game_update_notify on|off"
    await message.answer(reply)


@router.message(Command("group_weather", "group_love_island", "group_love_shop"))
async def group_game_notify_toggle(message: Message):
    """Separate, disabled-by-default group notification switches in private chat."""
    if not message.from_user or not _is_admin(message.from_user.id):
        return
    from jobs.group_game_notifications import WEATHER_KEY, ISLAND_KEY, SHOP_KEY, target

    parts = message.text.split(maxsplit=1)
    command = parts[0].split("@", 1)[0].lstrip("/")
    choices = {
        "group_weather": (WEATHER_KEY, "Погода в группе"),
        "group_love_island": (ISLAND_KEY, "Открытия Острова любви"),
        "group_love_shop": (SHOP_KEY, "Витрина Острова любви"),
    }
    if command not in choices:
        return
    key, label = choices[command]
    arg = parts[1].strip().lower() if len(parts) > 1 else ""
    if arg == "on" and target() is None:
        await message.answer("Не настроена тема Sunflower Land. Рассылка не включена.")
        return
    if arg in ("on", "off"):
        enabled = arg == "on"
        await bot_settings.set_bool(key, enabled)
    else:
        enabled = await bot_settings.get_bool(key, default=False)
    await message.answer(f"{label}: <b>{'включено' if enabled else 'выключено'}</b>.\n"
                         f"/{command} on|off")


@router.message(Command("admin"))
async def cmd_admin(message: Message):
    """Справка по админским командам (список не светится в меню "☰" бота)."""
    if message.from_user.id not in config.ADMIN_TELEGRAM_IDS:
        return

    await message.answer(
        "🛠 <b>Админские команды</b>\n\n"
        "/refresh_lp — ручной пересбор LP-лидерборда пула FLOWER/USDC "
        "(работает при LP_LEADERBOARD_ENABLED=true)\n"
        "/refresh_farms — устарело: данные фермеров обновляет sfl-collector из ночного дампа\n"
        "/backfill_post_images — восстановление картинок старых постов канала\n"
        "/tickets_check — сводка по tracked-фермам из последних снэпшотов лидерборда тикетов "
        "(сбор делает sfl-collector)\n"
        "/tracked_top — кто из tracked-фермеров сейчас в топ-500 лидерборда тикетов\n"
        "/track &lt;farm_id | @ник | telegram_id&gt; [on|off] — вкл/выкл отслеживание "
        "тикетов за игрока (без on|off — статус), игрок получает уведомление\n"
        "/subscriber_notify on|off — уведомления в личку о подписке/отписке от канала\n"
        "/tickets_weekly_notify on|off — еженедельная рассылка отчёта по лидерборду тикетов в группу\n"
        "/game_update_notify on|off — уведомления о новых версиях Sunflower Land (без аргумента — статус)\n"
        "/group_weather on|off — погода в теме Sunflower Land\n"
        "/group_love_island on|off — открытия острова\n"
        "/group_love_shop on|off — витрина раз в день\n"
        "/whois &lt;farm_id | @ник | telegram_id&gt; — кто привязал ферму\n"
        "/unlink &lt;farm_id&gt; — снять привязку фермы (с подтверждением)\n"
        "/bind_notify on|off — уведомления в личку о каждой новой привязке фермы\n"
        "/admin — эта справка"
    )


def _farmer_card(farmer) -> str:
    """Карточка привязки для /whois и /unlink."""
    tg = f"@{esc(farmer['telegram_username'])}" if farmer["telegram_username"] else "без ника"
    created = farmer["created_at"].strftime("%Y-%m-%d %H:%M UTC") if farmer["created_at"] else "—"
    return (
        f"🌾 Ферма <b>#{farmer['farm_id']}</b> ({esc(farmer['game_username'], empty='без ника')})\n"
        f"👤 Telegram: {tg}, id <code>{farmer['telegram_id']}</code>\n"
        f"📅 Привязана: {created}\n"
        f"🎟 Отслеживание тикетов: {'вкл' if farmer['tickets_tracked'] else 'выкл'}"
    )


async def _find_farmer(query: str):
    """@ник -> по нику в Telegram; число -> сначала farm_id, затем telegram_id; иначе — как ник."""
    query = query.strip()
    if query.startswith("@"):
        return await db.get_farmer_by_telegram_username(query[1:])
    farm_id = _parse_farm_id(query)
    if farm_id is None:
        return await db.get_farmer_by_telegram_username(query)
    return await db.get_farmer_by_farm(farm_id) or await db.get_farmer_by_telegram(farm_id)


@router.message(Command("whois"))
async def cmd_whois(message: Message):
    if not _is_admin(message.from_user.id):
        return

    args = message.text.split(maxsplit=1)
    if len(args) < 2:
        await message.answer("Использование: /whois &lt;farm_id | @ник | telegram_id&gt;")
        return

    farmer = await _find_farmer(args[1])
    if farmer is None:
        await message.answer("Привязка не найдена.")
        return
    await message.answer(_farmer_card(farmer))


@router.message(Command("track"))
async def cmd_track(message: Message):
    """
    Админское вкл/выкл отслеживания тикетов за чужую ферму:
    /track <farm_id | @ник | telegram_id> [on|off] — без on|off просто статус.
    """
    if not _is_admin(message.from_user.id):
        return

    args = message.text.split(maxsplit=2)
    if len(args) < 2:
        await message.answer("Использование: /track &lt;farm_id | @ник | telegram_id&gt; [on|off]")
        return

    enabled: bool | None = None
    if len(args) == 3:
        arg = args[2].strip().lower()
        if arg not in ("on", "off"):
            await message.answer("Второй аргумент — только on или off.")
            return
        enabled = arg == "on"

    farmer = await _find_farmer(args[1])
    if farmer is None:
        await message.answer("Привязка не найдена.")
        return

    if enabled is None:
        await message.answer(_farmer_card(farmer))
        return

    pool = await db.get_pool()
    await tickets_leaderboard.set_tracking(pool, farmer["telegram_id"], enabled)

    status = "включено ✅" if enabled else "выключено"
    tg = f"@{esc(farmer['telegram_username'])}" if farmer["telegram_username"] else "без ника"
    await message.answer(
        f"🎟 Отслеживание тикетов — ферма <b>#{farmer['farm_id']}</b> "
        f"({esc(farmer['game_username'], empty='без ника')}, {tg})\n"
        f"Статус: <b>{status}</b>"
    )

    # Игроку — честное уведомление, что админ поменял ему настройку
    try:
        await message.bot.send_message(
            farmer["telegram_id"],
            "Админ изменил настройку отслеживания тикетов.\n\n"
            + _tracking_status_text(farmer, enabled),
            reply_markup=menu_keyboard(enabled, _farm_access(farmer)),
        )
    except Exception:
        log.exception("Не удалось уведомить игрока %s о смене отслеживания", farmer["telegram_id"])


@router.message(Command("unlink"))
async def cmd_unlink(message: Message):
    if not _is_admin(message.from_user.id):
        return

    args = message.text.split(maxsplit=1)
    farm_id = _parse_farm_id(args[1]) if len(args) > 1 else None
    if farm_id is None:
        await message.answer("Использование: /unlink &lt;farm_id&gt;")
        return

    farmer = await db.get_farmer_by_farm(farm_id)
    if farmer is None:
        await message.answer(f"Ферма <b>#{farm_id}</b> ни к кому не привязана.")
        return

    await message.answer(
        f"{_farmer_card(farmer)}\n\nСнять привязку?",
        reply_markup=unlink_keyboard(farm_id),
    )


@router.callback_query(F.data.startswith("unlink:"))
async def confirm_unlink(callback: CallbackQuery):
    if not _is_admin(callback.from_user.id):
        await callback.answer()
        return

    _, raw_farm_id, mode = callback.data.split(":", 2)
    farm_id = _parse_farm_id(raw_farm_id)
    if farm_id is None:
        await callback.answer()
        return

    farmer = await db.delete_farmer_by_farm(farm_id)
    if farmer is None:
        await callback.message.edit_text(f"Ферма <b>#{farm_id}</b> уже не привязана.")
        await callback.answer()
        return

    log.info(
        "Админ %s снял привязку фермы %s (telegram_id %s)",
        callback.from_user.id, farm_id, farmer["telegram_id"],
    )

    note = ""
    if mode == "notify":
        try:
            await callback.bot.send_message(
                farmer["telegram_id"],
                f"ℹ️ Привязка фермы <b>#{farm_id}</b> к твоему аккаунту снята администратором.\n"
                f"Вопросы — в <a href=\"{COMMUNITY_CHAT_URL}\">чат сообщества</a>.",
            )
            note = "\nПользователь уведомлён."
        except Exception:
            log.warning("Не удалось уведомить %s об отвязке", farmer["telegram_id"], exc_info=True)
            note = "\n⚠️ Уведомить пользователя не удалось (бот заблокирован?)."

    await callback.message.edit_text(
        f"✅ Привязка фермы <b>#{farm_id}</b> снята.{note}\n"
        f"Теперь её может привязать настоящий владелец."
    )
    await callback.answer()


@router.callback_query(F.data == "unlink_cancel")
async def cancel_unlink(callback: CallbackQuery):
    await callback.message.edit_text("Окей, привязку не трогаю.")
    await callback.answer()


@router.message(Command("bind_notify"))
async def bind_notify_toggle(message: Message):
    """Вкл/выкл уведомления админу о каждой новой привязке фермы."""
    if not _is_admin(message.from_user.id):
        return

    args = message.text.split(maxsplit=1)
    arg = args[1].strip().lower() if len(args) > 1 else ""

    if arg not in ("on", "off"):
        enabled = await bot_settings.get_bool(BIND_NOTIFY_KEY, default=True)
        await message.answer(
            f"Уведомления о новых привязках ферм: "
            f"<b>{'включены' if enabled else 'выключены'}</b>.\n"
            f"Переключить: /bind_notify on|off"
        )
        return

    await bot_settings.set_bool(BIND_NOTIFY_KEY, arg == "on")
    await message.answer(
        f"{'✅ Включил' if arg == 'on' else '🔕 Выключил'} уведомления о новых привязках ферм."
    )


@router.message()
async def handle_unknown(message: Message):
    await message.answer(
        "🤖 Я пока не умею общаться с фермерами и давать советы — "
        "но в нашем чате тебе точно помогут!\n\n"
        f"👉 <a href=\"{COMMUNITY_CHAT_URL}\">Присоединиться к чату</a>"
    )
