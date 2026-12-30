"""Точка входа Telegram-бота (aiogram 3, polling)."""
import asyncio
import logging
import os
from datetime import datetime, timedelta, timezone
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

from aiogram import Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.client.telegram import TelegramAPIServer
from aiogram.enums import ParseMode
from aiogram.types import BotCommand, BotCommandScopeAllPrivateChats, BotCommandScopeDefault, BotCommandScopeChat, MenuButtonWebApp, WebAppInfo

from bot.channel import router as channel_router
from bot.handlers import router
from bot.farm_notifications import router as farm_notifications_router
from bot.join_verify import router as join_verify_router
from bot.subscriber_notify import router as subscriber_notify_router
from shared import bot_settings, config, db, telegram_stats, tickets_leaderboard

logging.basicConfig(level=logging.INFO)
# httpx логирует на INFO полный URL каждого запроса, а у The Graph ключ
# зашит прямо в URL (jobs/lp_leaderboard.py) — иначе он в каждой строке лога
logging.getLogger("httpx").setLevel(logging.WARNING)
log = logging.getLogger("goblin-bot")

TELEGRAM_STATS_INTERVAL_SEC = 900  # раз в 15 минут — данные не горят, на сайте свой кэш на 10 мин
LP_LEADERBOARD_INTERVAL_SEC = 3600  # почасовой пересбор LP-лидерборда пула FLOWER/USDC
JOIN_VERIFY_CHECK_INTERVAL_SEC = 300  # напоминания/таймауты заявок в чат

MOSCOW_TZ = ZoneInfo("Europe/Moscow")
WEEKLY_NOTIFY_WEEKDAY = 0  # понедельник (datetime.weekday(): 0 = Monday)
WEEKLY_NOTIFY_HOUR = 3
WEEKLY_NOTIFY_CHECK_INTERVAL_SEC = 300  # как часто перепроверять, не пропущено ли окно
WEEKLY_NOTIFY_LAST_SENT_KEY = "tickets_weekly_notify_last_sent"

# Со стартом новой главы SFL игра обнуляет тикеты, поэтому старое
# farmers.tickets_excluded (низкий ранг прошлой главы) неактуально и должно
# быть сброшено один раз при наступлении этого момента. Дата — из env
# (формат ISO 8601), на каждую новую главу обновляется переменная, а не код.
NEW_CHAPTER_START = datetime.fromisoformat(
    os.environ.get("NEW_CHAPTER_START", "2026-11-02T00:00:00+00:00")
)
if NEW_CHAPTER_START.tzinfo is None:
    NEW_CHAPTER_START = NEW_CHAPTER_START.replace(tzinfo=timezone.utc)
CHAPTER_RESET_CHECK_INTERVAL_SEC = 300
# Ключ привязан к дате главы: новая глава = новый ключ = новый одноразовый сброс.
CHAPTER_RESET_DONE_KEY = "tickets_excluded_reset_" + NEW_CHAPTER_START.strftime("%Y_%m_%d")


async def refresh_telegram_stats_loop(bot: Bot) -> None:
    """Периодически считает подписчиков канала и пишет в telegram_stats."""
    while True:
        try:
            count = await bot.get_chat_member_count(f"@{config.SUBSCRIBER_CHANNEL}")
            await telegram_stats.save_telegram_subscriber_count(
                config.SUBSCRIBER_CHANNEL, count
            )
            log.info("Обновлена статистика канала @%s: %s подписчиков",
                      config.SUBSCRIBER_CHANNEL, count)
        except Exception:
            log.exception("Ошибка обновления статистики канала @%s", config.SUBSCRIBER_CHANNEL)
        await asyncio.sleep(TELEGRAM_STATS_INTERVAL_SEC)


def _current_notify_window(now: datetime) -> str | None:
    """
    ID окна отправки (дата понедельника-триггера, YYYY-MM-DD), если сейчас
    >= 03:00 МСК текущей недели с ВС на ПН, иначе None (окно ещё не наступило).
    """
    days_since_monday = now.weekday() - WEEKLY_NOTIFY_WEEKDAY
    monday = (now - timedelta(days=days_since_monday)).replace(
        hour=0, minute=0, second=0, microsecond=0
    )
    trigger = monday.replace(hour=WEEKLY_NOTIFY_HOUR)
    if now < trigger:
        return None
    return monday.date().isoformat()


async def game_update_notify_loop(bot: Bot) -> None:
    """Раз в минуту проверяет фид релизов sunflower-land и шлёт уведомление о новой версии."""
    from jobs.game_update_notify import run_game_update_notify_loop

    await run_game_update_notify_loop(bot)


async def lp_leaderboard_loop() -> None:
    """Почасовой пересбор LP-лидерборда пула FLOWER/USDC (Uniswap v3, Base).

    По умолчанию выключен (LP_LEADERBOARD_ENABLED=false): фича заморожена
    до выноса в отдельный сервис с записью истории.
    """
    if not config.LP_LEADERBOARD_ENABLED:
        log.info("LP_LEADERBOARD_ENABLED=false — LP-лидерборд отключён")
        return
    if not os.environ.get("GRAPH_API_KEY") or not os.environ.get("SUBGRAPH_ID"):
        log.warning(
            "LP_LEADERBOARD_ENABLED=true, но GRAPH_API_KEY/SUBGRAPH_ID не заданы — "
            "почасовой пересбор LP-лидерборда пропущен"
        )
        return

    from jobs.lp_leaderboard import run_lp_leaderboard

    while True:
        try:
            await run_lp_leaderboard()
        except Exception:
            log.exception("Ошибка почасового пересбора LP-лидерборда")
        await asyncio.sleep(LP_LEADERBOARD_INTERVAL_SEC)


async def join_verify_loop(bot: Bot) -> None:
    """Напоминания и 24-часовой таймаут заявок на вступление в чат (bot/join_verify.py)."""
    if config.JOIN_VERIFY_CHAT_ID is None:
        log.info("JOIN_VERIFY_CHAT_ID не задан — проверка вступающих в чат выключена")
        return

    from bot.join_verify import process_timeouts

    while True:
        try:
            await process_timeouts(bot)
        except Exception:
            log.exception("Ошибка обработки таймаутов заявок в чат")
        await asyncio.sleep(JOIN_VERIFY_CHECK_INTERVAL_SEC)


async def tickets_weekly_notify_loop(bot: Bot) -> None:
    """
    Раз в неделю (ночь с ВС на ПН, 03:00 МСК) шлёт отчёт по местам в группу.

    Устойчиво к рестартам процесса: вместо одного долгого sleep до целевого
    момента (который пропускает окно, если рестарт пришёлся рядом с 03:00),
    периодически проверяет, наступило ли уже окно этой недели и не отправлен
    ли отчёт за него — прогресс хранится в bot_settings, а не в памяти.
    """
    from jobs.tickets_weekly_notify import run_tickets_weekly_notify

    # Дублирует отметку из bot_settings в памяти: если отчёт ушёл, а запись
    # в БД упала — без этого отчёт повторялся бы каждые 5 минут.
    sent_window: str | None = None

    while True:
        window = _current_notify_window(datetime.now(MOSCOW_TZ))
        if window is not None and window != sent_window:
            # Всё внутри try: необработанная ошибка (например, БД недоступна)
            # молча убила бы задачу, и отчёты прекратились бы до рестарта.
            try:
                last_sent = await bot_settings.get_str(WEEKLY_NOTIFY_LAST_SENT_KEY)
                if last_sent == window:
                    sent_window = window
                else:
                    await run_tickets_weekly_notify(bot)
                    sent_window = window
                    await bot_settings.set_str(WEEKLY_NOTIFY_LAST_SENT_KEY, window)
            except Exception:
                log.exception("Ошибка еженедельного уведомления о лидерборде тикетов")
        await asyncio.sleep(WEEKLY_NOTIFY_CHECK_INTERVAL_SEC)


async def tickets_excluded_reset_loop() -> None:
    """
    Одноразовый сброс farmers.tickets_excluded при наступлении новой главы
    (см. NEW_CHAPTER_START) — старый "низкий ранг" из прошлой главы перестаёт
    быть актуальным, т.к. тикеты обнуляются игрой. Флаг в bot_settings защищает
    от повторного сброса при рестартах процесса после NEW_CHAPTER_START.
    """
    while True:
        if datetime.now(timezone.utc) >= NEW_CHAPTER_START:
            try:
                already_done = await bot_settings.get_bool(CHAPTER_RESET_DONE_KEY, default=False)
                if not already_done:
                    pool = await db.get_pool()
                    count = await tickets_leaderboard.reset_all_excluded(pool)
                    await bot_settings.set_bool(CHAPTER_RESET_DONE_KEY, True)
                    log.info(
                        "Новая глава: сброшен tickets_excluded у %s фермеров", count
                    )
                return
            except Exception:
                # Не выходим — повторим через CHAPTER_RESET_CHECK_INTERVAL_SEC
                log.exception("Ошибка сброса tickets_excluded при смене главы")
        await asyncio.sleep(CHAPTER_RESET_CHECK_INTERVAL_SEC)


async def configure_farm_menu(bot, commands):
    if not config.FARM_NOTIFICATIONS_ENABLED:
        return False
    extra = BotCommand(command="farm_notify", description="Уведомления о готовности фермы")
    if config.FARM_FEATURE_PUBLIC:
        if config.MINIAPP_URL and config.MINIAPP_API_ENABLED:
            await bot.set_chat_menu_button(menu_button=MenuButtonWebApp(
                text="Моя ферма",web_app=WebAppInfo(url=config.MINIAPP_URL)))
        return True
    configured = 0
    for farm_id in config.FARM_FEATURE_TEST_IDS:
        farmer = await db.get_farmer_by_farm(farm_id)
        if not farmer or not config.farm_feature_allowed(farm_id,farmer["telegram_id"]):
            log.warning("Pilot binding is absent or not an authorized admin")
            continue
        uid=farmer["telegram_id"]
        await bot.set_my_commands([*commands,extra],scope=BotCommandScopeChat(chat_id=uid))
        if config.MINIAPP_URL and config.MINIAPP_API_ENABLED:
            accepted=await bot.set_chat_menu_button(chat_id=uid,menu_button=MenuButtonWebApp(
                text="Моя ферма",web_app=WebAppInfo(url=config.MINIAPP_URL)))
            if accepted is False:
                continue
            actual=await bot.get_chat_menu_button(chat_id=uid)
            if not isinstance(actual,MenuButtonWebApp) or actual.web_app.url!=config.MINIAPP_URL:
                log.warning("Pilot menu could not be verified")
                continue
            configured+=1
        log.info("Farm pilot menu configured for authorized farm %s",farm_id)
    return configured>0 and configured==len(config.FARM_FEATURE_TEST_IDS)


async def main():
    if not config.BOT_TOKEN:
        raise RuntimeError(
            "Переменная BOT_TOKEN не задана. "
            "Локально — в .env, на сервере — в переменных стека Portainer."
        )

    # TELEGRAM_API_BASE (локальный Bot API-сервер) имеет приоритет над прокси
    api_base = os.environ.get("TELEGRAM_API_BASE", "").strip()
    session = None
    if api_base:
        session = AiohttpSession(api=TelegramAPIServer.from_base(api_base))
        log.info("Использую Telegram API base: %s", api_base)
    elif config.TELEGRAM_PROXY:
        session = AiohttpSession(proxy=config.TELEGRAM_PROXY)
        # Только схема и хост — в URL прокси может быть логин:пароль
        proxy_url = urlsplit(config.TELEGRAM_PROXY)
        log.info("Использую прокси для Telegram: %s://%s:%s",
                 proxy_url.scheme, proxy_url.hostname, proxy_url.port)

    bot = Bot(
        token=config.BOT_TOKEN,
        default=DefaultBotProperties(parse_mode=ParseMode.HTML),
        session=session,
    )
    dp = Dispatcher()
    dp.include_router(farm_notifications_router)
    dp.include_router(router)
    dp.include_router(channel_router)
    dp.include_router(subscriber_notify_router)
    dp.include_router(join_verify_router)

    # Список команд для меню "☰" в Telegram — иначе игроки не узнают про /tracking_lb.
    # Старые команды могли быть заданы с другим scope (например, AllPrivateChats) —
    # такой scope перекрывает Default, поэтому очищаем оба явно перед записью новых.
    commands = [
        BotCommand(command="start", description="Привязать ферму"),
        BotCommand(command="tracking_lb", description="Отслеживание лидерборда тикетов"),
        BotCommand(command="tracking_on", description="Включить отслеживание тикетов"),
        BotCommand(command="tracking_off", description="Выключить отслеживание тикетов"),
    ]
    if config.FARM_FEATURE_PUBLIC and config.FARM_NOTIFICATIONS_ENABLED:
        commands.append(BotCommand(command="farm_notify",description="Уведомления о готовности фермы"))
    await bot.delete_my_commands(scope=BotCommandScopeDefault())
    await bot.delete_my_commands(scope=BotCommandScopeAllPrivateChats())
    await bot.set_my_commands(commands, scope=BotCommandScopeDefault())
    await bot.set_my_commands(commands, scope=BotCommandScopeAllPrivateChats())

    # Прогреваем пул соединений до настройки персонального меню пилота.
    await db.get_pool()
    pilot_menu_ready=False
    try:
        pilot_menu_ready=await configure_farm_menu(bot,commands)
    except Exception:
        log.warning("Mini App menu button unavailable; bot continues")

    from bot.miniapp_api import start_api
    try:
        miniapp_runner = await start_api(pilot_menu_ready=pilot_menu_ready)
    except Exception:
        log.exception("Mini App API unavailable; bot continues")
        miniapp_runner = None

    from jobs.sfl_announcements import run_announcements_loop
    from jobs.farm_notifications import run_loop as farm_notifications_loop

    from jobs.group_game_notifications import run_loop as group_game_loop

    group_game_task = asyncio.create_task(group_game_loop(bot))
    farm_notifications_task = asyncio.create_task(farm_notifications_loop(bot))
    stats_task = asyncio.create_task(refresh_telegram_stats_loop(bot))
    announcements_task = asyncio.create_task(run_announcements_loop(bot))
    weekly_notify_task = asyncio.create_task(tickets_weekly_notify_loop(bot))
    game_update_task = asyncio.create_task(game_update_notify_loop(bot))
    lp_leaderboard_task = asyncio.create_task(lp_leaderboard_loop())
    chapter_reset_task = asyncio.create_task(tickets_excluded_reset_loop())
    join_verify_task = asyncio.create_task(join_verify_loop(bot))

    log.info("Бот запущен, начинаю polling…")
    try:
        await dp.start_polling(
            bot,
            allowed_updates=[
                "message", "callback_query", "channel_post", "chat_member", "chat_join_request",
            ],
        )
    finally:
        group_game_task.cancel()
        farm_notifications_task.cancel()
        join_verify_task.cancel()
        stats_task.cancel()
        announcements_task.cancel()
        weekly_notify_task.cancel()
        game_update_task.cancel()
        lp_leaderboard_task.cancel()
        chapter_reset_task.cancel()
        await asyncio.gather(announcements_task, farm_notifications_task, group_game_task, return_exceptions=True)
        if miniapp_runner:
            await miniapp_runner.cleanup()
        await db.close_pool()


if __name__ == "__main__":
    asyncio.run(main())
