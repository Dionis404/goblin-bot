"""
Еженедельное уведомление в группу о местах в лидерборде тикетов SFL.

Отправляется в ночь с воскресенья на понедельник в 03:00 (Europe/Moscow).
В сообщение попадают только отслеживаемые фермы (farmers.tickets_tracked),
у которых есть снэпшот с rank <= RANK_CUTOFF (берётся последний перед
моментом отправки) — остальные в сообщение не включаются.

Запуск:
  python -m jobs.tickets_weekly_notify
  или run_tickets_weekly_notify(bot) из планировщика бота.
"""
import logging
from datetime import datetime, timezone

from aiogram import Bot

from shared import bot_settings, config, db, tickets_leaderboard
from shared.text import esc, split_message

log = logging.getLogger(__name__)

SETTING_KEY = "tickets_weekly_notify_enabled"


def _display_name(telegram_username: str | None, game_username: str | None, farm_id: int) -> str:
    """Имя для отчёта — уже экранированное: ник из игры приходит из SFL API как есть."""
    if telegram_username:
        return f"@{esc(telegram_username)}"
    if game_username:
        return esc(game_username)
    return f"Ферма #{farm_id}"


async def build_weekly_report(as_of: datetime | None = None) -> list[dict]:
    """Список {display_name, rank, tickets}, отсортированный по месту (по возрастанию)."""
    as_of = as_of or datetime.now(timezone.utc)
    pool = await db.get_pool()
    farmers = await tickets_leaderboard.get_tracked_farmers(pool)

    report = []
    for farmer in farmers:
        snapshot = await tickets_leaderboard.get_latest_snapshot_before(
            pool, farmer["farm_id"], as_of
        )
        if snapshot is None:
            continue
        report.append({
            "display_name": _display_name(
                farmer["telegram_username"], snapshot["game_username"], farmer["farm_id"]
            ),
            "rank": snapshot["rank"],
            "tickets": snapshot["tickets"],
        })

    report.sort(key=lambda r: r["rank"])
    return report


def format_report(report: list[dict]) -> str:
    if not report:
        return "🎟 На этой неделе никто из отслеживаемых фермеров не попал в топ-1200 лидерборда тикетов."

    lines = ["🎟 <b>Лидерборд тикетов — итоги недели</b>\n"]
    for r in report:
        lines.append(f"{r['display_name']} — {r['rank']} место — {r['tickets']} тикетов")
    return "\n".join(lines)


async def run_tickets_weekly_notify(bot: Bot) -> dict:
    if config.TICKETS_NOTIFY_CHAT_ID is None:
        log.warning("TICKETS_NOTIFY_CHAT_ID не задан — еженедельное уведомление пропущено")
        return {"sent": False, "reason": "no_chat_id"}

    if not await bot_settings.get_bool(SETTING_KEY, default=True):
        log.info("Еженедельное уведомление о лидерборде тикетов выключено (/tickets_weekly_notify off)")
        return {"sent": False, "reason": "disabled"}

    report = await build_weekly_report()
    text = format_report(report)

    # Идентификатор темы действует только в её чате. Отдельный чат отчётов
    # по-прежнему может быть обычной группой или каналом.
    thread_id = (
        config.REPOST_SUNFLOWERLAND_TOPIC_ID
        if config.TICKETS_NOTIFY_CHAT_ID == str(config.REPOST_CHAT_ID)
        else None
    )
    # Много tracked-фермеров -> отчёт может не влезть в лимит одного сообщения
    for chunk in split_message(text):
        await bot.send_message(config.TICKETS_NOTIFY_CHAT_ID, chunk, message_thread_id=thread_id)
    log.info("Еженедельное уведомление о лидерборде тикетов отправлено (%s фермеров в отчёте)",
              len(report))
    return {"sent": True, "count": len(report)}
