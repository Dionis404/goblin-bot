from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup, WebAppInfo
from shared import config


def confirm_keyboard(farm_id: int) -> InlineKeyboardMarkup:
    """Кнопки подтверждения привязки фермы."""
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="✅ Да, это я", callback_data=f"confirm:{farm_id}"
                ),
                InlineKeyboardButton(
                    text="❌ Нет", callback_data="cancel"
                ),
            ]
        ]
    )


def dispute_keyboard(farm_id: int) -> InlineKeyboardMarkup:
    """Кнопка жалобы, когда ферму уже привязал кто-то другой."""
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="🚩 Это моя ферма — сообщить админу",
                    callback_data=f"dispute:{farm_id}",
                )
            ]
        ]
    )


def unlink_keyboard(farm_id: int) -> InlineKeyboardMarkup:
    """Подтверждение админского /unlink — защита от опечатки в номере фермы."""
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="🗑 Отвязать", callback_data=f"unlink:{farm_id}:silent"
                ),
                InlineKeyboardButton(
                    text="🗑 Отвязать и уведомить", callback_data=f"unlink:{farm_id}:notify"
                ),
            ],
            [
                InlineKeyboardButton(text="❌ Отмена", callback_data="unlink_cancel"),
            ],
        ]
    )


def menu_keyboard(tickets_tracked: bool, farm_access: bool = False) -> InlineKeyboardMarkup:
    """Keep normal users' original menu during the restricted pilot."""
    label = "🎟 Отключить отслеживание тикетов" if tickets_tracked else "🎟 Включить отслеживание тикетов"
    rows = []
    if farm_access and config.FARM_NOTIFICATIONS_ENABLED:
        app_button = (InlineKeyboardButton(text="🌻 Личный кабинет", web_app=WebAppInfo(url=config.MINIAPP_URL))
                      if config.MINIAPP_URL and config.MINIAPP_API_ENABLED else
                      InlineKeyboardButton(text="🌻 Уведомления фермы", callback_data="farm_notify:menu"))
        rows.append([app_button])
    rows.append([InlineKeyboardButton(text=label, callback_data=f"tickets_tracking:{'off' if tickets_tracked else 'on'}")])
    return InlineKeyboardMarkup(inline_keyboard=rows)
