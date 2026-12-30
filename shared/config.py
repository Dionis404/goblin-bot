import os

# Локальный запуск: подхватываем .env, если установлен python-dotenv.
# В Docker переменные приходят через env_file, dotenv не требуется.
try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    pass


def env_flag(name: str, default: bool) -> bool:
    """Булев флаг из окружения: 1/true/yes/on (регистр не важен); не задан — default."""
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    return raw.lower() in {"1", "true", "yes", "on"}

# --- Telegram ---
BOT_TOKEN = os.environ.get("BOT_TOKEN")
TELEGRAM_PROXY = os.environ.get("TELEGRAM_PROXY", "").strip() or None
FARM_NOTIFICATIONS_ENABLED = env_flag("FARM_NOTIFICATIONS_ENABLED", True)
# API stays inside the docker shared-net. Mini App buttons are enabled only
# when its HTTPS URL is explicitly configured after the website release.
MINIAPP_API_ENABLED = env_flag("MINIAPP_API_ENABLED", True)
MINIAPP_API_PORT = int(os.environ.get("MINIAPP_API_PORT", "8088"))
# This tagged pilot is intentionally hard-locked to one farm and dev URL.
# No runtime environment variable can turn this release into a public rollout.
# A later, explicitly approved code release can remove the guard.
PILOT_RELEASE = True
FARM_FEATURE_PUBLIC = False if PILOT_RELEASE else env_flag("FARM_FEATURE_PUBLIC", False)
FARM_FEATURE_TEST_IDS = {62559} if PILOT_RELEASE else {
    int(x) for x in os.environ.get("FARM_FEATURE_TEST_IDS", "").split(",")
    if x.strip().isdigit() and 0 < int(x) < 2**63
}
MINIAPP_URL = "https://dev.goblincodex.fun/miniapp" if PILOT_RELEASE else os.environ.get("MINIAPP_URL", "").strip()
if MINIAPP_URL and not MINIAPP_URL.startswith("https://"):
    MINIAPP_URL = ""

# --- PostgreSQL (postgres-main, БД sfl) ---
DB_HOST = os.environ.get("DB_HOST", "postgres-main")
DB_PORT = int(os.environ.get("DB_PORT", "5432"))
DB_NAME = os.environ.get("DB_NAME", "sfl")
DB_USER = os.environ.get("DB_USER", "goblin")
DB_PASSWORD = os.environ.get("DB_PASSWORD")

# --- Канал для мониторинга подписок (подписки/отписки, статистика) ---
SUBSCRIBER_CHANNEL = os.environ.get("SUBSCRIBER_CHANNEL", "URGSFL").strip().lstrip("@") or None

# --- Чат с темами: репосты из канала ---
REPOST_CHAT_ID = int(os.environ.get("REPOST_CHAT_ID", "").strip()) if os.environ.get("REPOST_CHAT_ID", "").strip() else None
REPOST_YAKKAMON_TOPIC_ID = int(os.environ.get("REPOST_YAKKAMON_TOPIC_ID", "0") or "0") or None
REPOST_GOBINCODEX_TOPIC_ID = int(os.environ.get("REPOST_GOBINCODEX_TOPIC_ID", "0") or "0") or None
REPOST_SUNFLOWERLAND_TOPIC_ID = int(os.environ.get("REPOST_SUNFLOWERLAND_TOPIC_ID", "0") or "0") or None

# Cached public event API inside shared-net (not the game API).
GROUP_GAME_COLLECTOR_URL = os.environ.get("GROUP_GAME_COLLECTOR_URL", "http://sfl-collector-api:8000").strip()

# --- SFL API ---
SFL_API_BASE = os.environ.get("SFL_API_BASE", "https://api.sunflower-land.com")
# Ключ авторизации community API (передаётся в заголовке x-api-key)
SFL_API_KEY = os.environ.get("SFL_API_KEY", "").strip() or None
# Прокси для запросов к SFL API. Если не задан — берём тот же, что для Telegram.
SFL_PROXY = os.environ.get("SFL_PROXY", "").strip() or TELEGRAM_PROXY
# Ссылка на ферму для отображения
FARM_URL_TEMPLATE = os.environ.get(
    "FARM_URL_TEMPLATE", "https://sunflower-land.com/play/#/visit/{farm_id}"
)

# --- Защита от rate limit / спама ---
# Консервативные значения (точный лимит SFL API неизвестен).
# Лимит community API — по IP (~1 запрос / 5 с, при перегрузе 1 / 10 с) и общий
# для всех сервисов на VPS (бот, sfl-collector). 0.15 = не чаще
# одного запроса в ~6.7 с из этого процесса.
DEFAULT_API_RATE_PER_SEC = 0.15
API_RATE_PER_SEC = float(os.environ.get("API_RATE_PER_SEC", DEFAULT_API_RATE_PER_SEC))  # запросов/сек к SFL API
API_CONCURRENCY = int(os.environ.get("API_CONCURRENCY", "1"))         # одновременных запросов
USER_COOLDOWN_SEC = float(os.environ.get("USER_COOLDOWN_SEC", "5"))   # пауза между запросами одного юзера
API_MAX_RETRIES = int(os.environ.get("API_MAX_RETRIES", "3"))         # повторы при 429
API_RETRY_BACKOFF = float(os.environ.get("API_RETRY_BACKOFF", "2"))   # базовая пауза backoff, сек

# --- Администраторы бота (доступ к служебным командам, например /refresh_lp) ---
ADMIN_TELEGRAM_IDS = {
    int(x) for x in os.environ.get("ADMIN_TELEGRAM_IDS", "").split(",") if x.strip()
}

def farm_feature_allowed(farm_id: int, telegram_id: int) -> bool:
    """Fail closed: pilot requires both the selected farm and an existing admin."""
    return FARM_FEATURE_PUBLIC or (
        farm_id in FARM_FEATURE_TEST_IDS and telegram_id in ADMIN_TELEGRAM_IDS
    )


# --- Уведомления о подписке/отписке от канала @URGSFL ---
# Кому в личку слать уведомления и кто командой /subscriber_notify управляет тогглом.
# Берём первого (единственного) администратора из ADMIN_TELEGRAM_IDS — отдельная
# переменная не нужна, пока админ один.
NOTIFY_ADMIN_TELEGRAM_ID = next(iter(ADMIN_TELEGRAM_IDS), None)

# --- Лидерборд тикетов SFL (ticket_leaderboard_snapshots) ---
# Группа, куда шлётся еженедельное сравнение мест (ночь с ВС на ПН, 03:00 МСК).
TICKETS_NOTIFY_CHAT_ID = os.environ.get("TICKETS_NOTIFY_CHAT_ID", "").strip() or None
# Пауза между запросами к разным фермам в почасовом сборе — у community API
# (/community/data?type=ticketLeaderboard) жёсткий лимит, 0.5с даёт сплошной 429.
TICKETS_DELAY_BETWEEN_FARMS_SEC = float(os.environ.get("TICKETS_DELAY_BETWEEN_FARMS_SEC", "6"))
# Почасовой сбор лидерборда тикетов переехал в sfl-collector навсегда
# (там он выполняется под общим лимитом SFL API). Бот только читает снэпшоты
# для еженедельного отчёта, /tracking_lb и /tickets_check — таблицы те же.

# --- LP-лидерборд пула FLOWER/USDC (jobs/lp_leaderboard.py) ---
# По умолчанию выключен: фича заморожена до выноса в отдельный сервис с
# записью истории (lp_snapshots). Включение — LP_LEADERBOARD_ENABLED=true,
# тогда дополнительно нужны GRAPH_API_KEY и SUBGRAPH_ID.
LP_LEADERBOARD_ENABLED = env_flag("LP_LEADERBOARD_ENABLED", default=False)

# --- Уведомления о новых версиях игры (jobs/game_update_notify.py) ---
# Чат, куда шлётся сообщение о свежем релизе sunflower-land. Отдельная
# переменная (не переиспользуем TICKETS_NOTIFY_CHAT_ID впрямую), но по
# умолчанию — тот же чат, что и для лидерборда тикетов.
GAME_UPDATE_NOTIFY_CHAT_ID = (
    os.environ.get("GAME_UPDATE_NOTIFY_CHAT_ID", "").strip() or TICKETS_NOTIFY_CHAT_ID
)
# Atom-фид релизов игры и частота опроса.
GAME_UPDATE_FEED_URL = os.environ.get(
    "GAME_UPDATE_FEED_URL", "https://github.com/sunflower-land/sunflower-land/releases.atom"
)
GAME_UPDATE_POLL_INTERVAL_SEC = int(os.environ.get("GAME_UPDATE_POLL_INTERVAL_SEC", "60"))

# --- AI-перевод changelog'а на русский (OpenAI-совместимый эндпоинт) ---
# По умолчанию — routerai.ru (тот же провайдер, что и ROUTERAI_API_KEY для
# остальных AI-задач в проекте); можно указать любой OpenAI-совместимый base URL.
# Ключ по умолчанию берём из уже существующего ROUTERAI_API_KEY — отдельно
# задавать не обязательно.
AI_TRANSLATE_API_BASE = os.environ.get("AI_TRANSLATE_API_BASE", "https://routerai.ru/api/v1")
AI_TRANSLATE_API_KEY = (
    os.environ.get("AI_TRANSLATE_API_KEY", "").strip()
    or os.environ.get("ROUTERAI_API_KEY", "").strip()
    or None
)
AI_TRANSLATE_MODEL = os.environ.get("AI_TRANSLATE_MODEL", "anthropic/claude-haiku-5.5")

# --- Официальные анонсы Sunflower Land из Discord ---
SFL_ANNOUNCEMENTS_ENABLED = env_flag("SFL_ANNOUNCEMENTS_ENABLED", default=True)
SFL_ANNOUNCEMENTS_CHAT_ID = (
    os.environ.get("SFL_ANNOUNCEMENTS_CHAT_ID", "").strip()
    or (f"@{SUBSCRIBER_CHANNEL}" if SUBSCRIBER_CHANNEL else None)
)

# --- Проверка вступающих в чат (bot/join_verify.py) ---
# Чат, заявки на вступление в который бот обрабатывает: шлёт правила и
# эмодзи-капчу, после правильного ответа одобряет. Пусто = функция выключена,
# заявки ждут ручного решения админа, как раньше.
JOIN_VERIFY_CHAT_ID = int(os.environ["JOIN_VERIFY_CHAT_ID"]) if os.environ.get("JOIN_VERIFY_CHAT_ID", "").strip() else None
# Ссылка на правила чата на сайте
CHAT_RULES_URL = os.environ.get("CHAT_RULES_URL", "").strip() or None
# Канал (без @), подписка на который обязательна для вступления. По умолчанию —
# тот же канал, что для мониторинга подписок. Бот должен быть его админом,
# иначе Telegram не отдаёт статус участника. Пусто и без SUBSCRIBER_CHANNEL —
# проверка подписки выключена.
REQUIRED_CHANNEL = (
    os.environ.get("REQUIRED_CHANNEL", "").strip().lstrip("@") or SUBSCRIBER_CHANNEL or None
)
