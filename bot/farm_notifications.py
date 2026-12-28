"""Private Telegram settings and opt-in for farm readiness."""
import re
from datetime import datetime, timedelta, timezone
from aiogram import F, Router
from aiogram.filters import Command
from aiogram.types import CallbackQuery, Message, InlineKeyboardButton, InlineKeyboardMarkup, WebAppInfo
from shared import config, db, farm_notifications as prefs

router = Router()
router.message.filter(F.chat.type == "private")
router.callback_query.filter(F.message.chat.type == "private")


async def allowed_farmer(uid):
    farmer = await db.get_farmer_by_telegram(uid)
    return farmer if farmer and config.farm_feature_allowed(farmer["farm_id"], uid) else None


def settings_view(row):
    enabled = row["enabled"]
    categories = set(row["categories"])
    quiet = ("выключены" if row["quiet_start"] is None else
             f"{prefs.format_time(row['quiet_start'])}–{prefs.format_time(row['quiet_end'])} (UTC{prefs.format_offset(row['utc_offset'])})")
    diag=prefs.notification_diagnostics(row)
    def local(value):
        if not value:return "ещё нет данных"
        return datetime.fromisoformat(value).astimezone(timezone(timedelta(minutes=row["utc_offset"]))).strftime("%d.%m %H:%M")
    modes={"disabled":"выключены","quiet":"пауза до "+local(diag["quietUntil"]),"no_categories":"нет выбранных событий","active":"работают"}
    delivery={"pending":"отправка начата","sent":"отправлено","retry":"повторим после ограничения Telegram","rejected":"Telegram отклонил сообщение","uncertain":"доставка не подтверждена","forbidden":"бот заблокирован"}
    diagnostics=(f"Сейчас: <b>{modes[diag['mode']]}</b>\n"
                 f"Последняя проверка: {local(diag['lastCheckAt'])}\n"
                 f"Последнее успешное сообщение: {local(diag['lastDeliveryAt'])}\n")
    if diag["lastDeliveryStatus"] in delivery:
        diagnostics+=f"Последняя попытка: {delivery[diag['lastDeliveryStatus']]}\n"
    text = (
        "🌻 <b>Твои уведомления</b>\n\n"
        f"Уведомления: <b>{'включены' if enabled else 'выключены'}</b>\n"
        f"Режим: {'Быстрые напоминания' if row.get('fast_mode',True) else 'Только после проверки'}\n"
        f"Выбрано событий: {len(categories)} из {len(prefs.CATEGORIES)}\n"
        f"Тихие часы: {quiet}\n"
        "За 30 минут до тишины напомню о делах, которые будут готовы в её первый час.\n"
        f"Часовой пояс: UTC{prefs.format_offset(row['utc_offset'])}\n"
        f"Напоминание об уборке у друзей: {prefs.format_time(row['social_reminder_minute']) if row.get('social_reminder_minute') is not None else 'выключено'} (настройки в ЛК)\n"
        f"{diagnostics}\n"
        "Подскажу, когда пора собирать урожай, кормить питомцев или забирать готовые ресурсы. "
        "Соберу новые дела в одно сообщение и не буду повторяться.\n\n"
        "⚡ <b>Быстрые напоминания</b> приходят по таймеру. Активную ферму проверяю до раза в 2 минуты; "
        "если уже успел собрать, просто пропусти напоминание. В обычном режиме жду подтверждения (обычно от 5 минут). "
        "Если посадить и собрать между проверками, могу не заметить сбор.\n\n"
        "📜 Напишу только про выгодные доставки. Прибыль оцениваю по медиане цен за 7 дней.\n\n"
        "Выбери, о чём напоминать. Чтобы менять тихие часы, открой кабинет или используй <code>/farm_quiet 00:00 08:00 +05:00</code>."
    )
    def button(label, value):
        return InlineKeyboardButton(text=label, callback_data="farm_notify:"+value)
    choices = [button(("✅ " if k in categories else "▫️ ")+label, "cat:"+k)
               for k,label in prefs.CATEGORIES.items()]
    rows = [[button("🔕 Выключить" if enabled else "🔔 Включить", "off" if enabled else "on")]]
    if config.MINIAPP_URL and config.MINIAPP_API_ENABLED:
        rows.insert(0,[InlineKeyboardButton(text="🌻 Настройки в личном кабинете",web_app=WebAppInfo(url=config.MINIAPP_URL+("&" if "?" in config.MINIAPP_URL else "?")+"tab=notify"))])
    rows.append([button("⚡ Включить быстрые напоминания" if not row.get("fast_mode",True) else "✓ Быстрые напоминания", "fast" if not row.get("fast_mode",True) else "strict")])
    rows.extend([choices[i:i+2] for i in range(0,len(choices),2)])
    rows.append([button("Выбрать всё","all"),button("Снять всё","none")])
    rows.append([button("🌙 00:00–08:00", "quiet"),button("Без тихих часов", "loud")])
    return text, InlineKeyboardMarkup(inline_keyboard=rows)


@router.message(Command("farm_notify"))
async def cmd_farm_notify(message: Message):
    if not config.FARM_NOTIFICATIONS_ENABLED:
        await message.answer("Уведомления фермы пока недоступны.")
        return
    if not await allowed_farmer(message.from_user.id):
        await message.answer("Сначала привяжи ферму через /start." if config.FARM_FEATURE_PUBLIC else "Уведомления пока проходят тестирование.")
        return
    row = await prefs.get_settings(message.from_user.id)
    if row is None:
        await message.answer("Сначала привяжи ферму через /start.")
        return
    text, keyboard = settings_view(row)
    await message.answer(text, reply_markup=keyboard)


def parse_quiet(text):
    if text.strip().lower() == "off":
        return None, None, None
    match = re.fullmatch(r"(\d\d):(\d\d)\s+(\d\d):(\d\d)\s+([+-])(\d\d):(\d\d)", text.strip())
    if not match:
        raise ValueError
    sh,sm,eh,em,sign,oh,om = match.groups()
    sh,sm,eh,em,oh,om = map(int,(sh,sm,eh,em,oh,om))
    start,end=sh*60+sm,eh*60+em
    offset=(oh*60+om)*(1 if sign=="+" else -1)
    if sh>23 or eh>23 or sm>59 or em>59 or om>59 or not -720<=offset<=840 or start==end:
        raise ValueError
    return start,end,offset


@router.message(Command("farm_quiet"))
async def cmd_farm_quiet(message: Message):
    if not config.FARM_NOTIFICATIONS_ENABLED:
        await message.answer("Уведомления фермы пока недоступны.")
        return
    if not await allowed_farmer(message.from_user.id):
        await message.answer("Сначала привяжи ферму через /start." if config.FARM_FEATURE_PUBLIC else "Уведомления пока проходят тестирование.")
        return
    row = await prefs.get_settings(message.from_user.id)
    if row is None:
        await message.answer("Сначала привяжи ферму через /start.")
        return
    try:
        parts=message.text.split(maxsplit=1)
        args = parse_quiet(parts[1] if len(parts)>1 else "")
    except ValueError:
        await message.answer("Пример: <code>/farm_quiet 23:00 08:00 +05:00</code>\nОтключить: /farm_quiet off")
        return
    row = await prefs.set_quiet(message.from_user.id,*args)
    if row:
        text, keyboard = settings_view(row)
        await message.answer(text,reply_markup=keyboard)


@router.callback_query(F.data.startswith("farm_notify:"))
async def callback_settings(callback: CallbackQuery):
    if not config.FARM_NOTIFICATIONS_ENABLED:
        await callback.answer("Уведомления пока недоступны.",show_alert=True)
        return
    uid=callback.from_user.id
    if not await allowed_farmer(uid):
        await callback.answer("Уведомления пока проходят тестирование.",show_alert=True)
        return
    row=await prefs.get_settings(uid)
    if not row:
        await callback.answer("Сначала привяжи ферму через /start.",show_alert=True)
        return
    action=callback.data.removeprefix("farm_notify:")
    if action in ("on","off"):
        row=await prefs.set_enabled(uid, action=="on")
    elif action in ("fast","strict"):
        row=await prefs.set_fast_mode(uid,action=="fast")
    elif action.startswith("cat:") and action[4:] in prefs.CATEGORIES:
        row=await prefs.toggle_category(uid,action[4:])
    elif action in ("all","none"):
        row=await prefs.set_categories(uid,action=="all")
    elif action=="quiet":
        row=await prefs.set_quiet(uid,0,480,None)
    elif action=="loud":
        row=await prefs.set_quiet(uid,None,None,None)
    elif action!="menu":
        await callback.answer("Неизвестная настройка.")
        return
    if not row:
        await callback.answer("Ферма больше не привязана.",show_alert=True)
        return
    text,keyboard=settings_view(row)
    await callback.answer("Настройки сохранены" if action!="menu" else None)
    if action=="menu":
        await callback.message.answer(text,reply_markup=keyboard)
    else:
        from aiogram.exceptions import TelegramBadRequest
        try:
            await callback.message.edit_text(text,reply_markup=keyboard)
        except TelegramBadRequest as exc:
            if "message is not modified" not in str(exc):
                raise
