# goblin-bot

Telegram-бот сообщества [GoblinCodex](https://goblincodex.fun) — экосистемы для игроков Sunflower Land.

> **Архитектура.** Бот — чистый Telegram-сервис. HTTP-API для сайта, кэш ферм
> (`farm_cache`), сбор лидерборда тикетов и ежедневное обновление данных
> фермеров переехали в [sfl-collector](https://github.com/Dionis404/sfl-collector)
> (там же единый API `sfl-api`). Бот использует Community API для проверки
> фермы при `/start` и для загрузки официальных анонсов.

## Что умеет

**Бот (личка, в группах молчит)**
- `/start` — привязка номера фермы к Telegram-аккаунту (проверка через community API SFL, подтверждение по нику, привязка 1-к-1 и без возможности сменить)
- `/farm_notify` — личные уведомления о готовности урожая, ресурсов и других механик; выключены, пока игрок сам не включит их.
- `/farm_quiet 00:00 08:00 +05:00` — тихие часы и часовой пояс; `/farm_quiet off` снимает ограничение.
- `/tracking_lb` — включить/выключить личное отслеживание места в лидерборде тикетов; если ферма в топ-1200, раз в неделю (ночь с ВС на ПН, 03:00 МСК) сводка уходит в группу
- `/refresh_lp` — админская команда, ручной пересбор LP-лидерборда пула FLOWER/USDC (работает при `LP_LEADERBOARD_ENABLED=true`, см. ниже)
- `/refresh_farms` — устарело: данные фермеров обновляет sfl-collector из ночного дампа, команда отвечает пояснением
- `/subscriber_notify on|off` — админская команда, уведомления в личку о подписке/отписке от канала `@URGSFL`
- `/tickets_weekly_notify on|off` — админская команда, вкл/выкл еженедельную рассылку отчёта по лидерборду тикетов в группу
- `/game_update_notify on|off` — админская команда в личке бота для включения и отключения уведомлений о новых версиях Sunflower Land. Без аргумента показывает статус. По умолчанию рассылка включена, если настроен чат.
- `/whois <farm_id | @ник | telegram_id>`, `/unlink <farm_id>` — админские команды: кто привязал ферму / снять привязку (с подтверждением, опционально с уведомлением пользователя). Владение фермой при привязке не проверяется — если ферма уже занята, бот показывает кнопку «🚩 Это моя ферма — сообщить админу»: админу сразу приходит карточка привязки с кнопками отвязки (жалоба — не чаще раза в 10 минут от человека)
- `/bind_notify on|off` — админская команда, уведомления в личку о каждой новой привязке фермы (по умолчанию включены)
- `/admin` — админская команда, справка со списком всех админских команд (в меню "☰" бота они не светятся)
- Проверка вступающих в чат (`JOIN_VERIFY_CHAT_ID`): на заявку бот присылает в личку ссылку на правила (`CHAT_RULES_URL`) и эмодзи-капчу; правильный ответ — согласие с правилами, затем проверка подписки на канал (`REQUIRED_CHANNEL`, по умолчанию `SUBSCRIBER_CHANNEL`; не подписан — кнопки «Подписаться» / «Я подписался»), после чего заявка одобряется. 3 неверных ответа — отказ; без ответа через 12 ч напоминание (best effort — Telegram даёт писать заявителю только 5 минут, если тот не запускал бота), через 24 ч отказ. Админу приходят уведомления о каждой новой заявке, принятии, отказах, таймаутах и ошибках; о заявках в чаты без автопроверки (JOIN_VERIFY_CHAT_ID не задан или другой чат) — тоже. В группе нужно включить «Одобрение новых участников», бот — админ с правом «Приглашать пользователей»; для проверки подписки бот должен быть админом канала
- Зеркалирует посты канала [@URGSFL](https://t.me/URGSFL) в таблицу `telegram_posts` (polling, без вебхука на сайте)
- Считает подписчиков `@URGSFL` каждые 15 минут → `telegram_stats`
- Защита от rate limit SFL API (throttle + anti-spam + retry на 429)

**Фоновые задачи (`jobs/`, крутятся внутри `bot/main.py`)**
- Официальные анонсы Sunflower Land → `sfl_announcements.py`. Раз в три минуты бот проверяет ленту Discord, переводит текст на русский через RouterAI (Claude Haiku 5.5) и публикует его с картинками, ссылкой на оригинал и хештегом `#sunflowerland`. Длинные анонсы публикуются одним сообщением с картинками через Telegram Rich Messages. При первом запуске бот публикует последний анонс, далее только новые. Нужны `SFL_API_KEY` и `AI_TRANSLATE_API_KEY` или `ROUTERAI_API_KEY`. Канал берётся из `SFL_ANNOUNCEMENTS_CHAT_ID`, по умолчанию это `@SUBSCRIBER_CHANNEL` (`@URGSFL`). Боту нужно право публиковать посты в канале. Выключение — `SFL_ANNOUNCEMENTS_ENABLED=false`.
- Еженедельная рассылка отчёта по местам в лидерборде тикетов → `tickets_weekly_notify.py` (читает снэпшоты, которые собирает [sfl-collector](https://github.com/Dionis404/sfl-collector) в те же таблицы `top500_snapshots`/`ticket_leaderboard_snapshots`)
- Одноразовый сброс `farmers.tickets_excluded` при старте новой главы → `tickets_excluded_reset_loop` в `bot/main.py`; дата главы задаётся переменной `NEW_CHAPTER_START` (ISO 8601), ключ идемпотентности строится от даты — новая глава = новая переменная = новый сброс
- Почасовой пересбор LP-лидерборда пула FLOWER/USDC (Uniswap v3, Base, через The Graph) → `lp_leaderboard.py` — **по умолчанию выключен** (`LP_LEADERBOARD_ENABLED=false`): фича заморожена до выноса в отдельный сервис с записью истории. При включении нужны `GRAPH_API_KEY`/`SUBGRAPH_ID`; таблицы `lp_current`/`lp_meta` не удаляются

## Уведомления о готовности фермы

- 20 переключаемых категорий, личная привязка фермы, одно сообщение на проверку. Состояние отправки хранится в PostgreSQL, чтобы не повторять сообщение при каждом проходе/рестарте.
- Worker читает только существующий `farm_cache` и просит collector обновить устаревшие снимки через `farm_refresh_queue` (не более 1 постановки за 30 секунд, очередь не раздувается). Прямых игровых API-запросов нет.
- Проверяется живой снимок не старше 5 минут (ночной дамп не используется для оповещений), готовность считается **на время снимка**, а не на момент отправки. Новые циклы обычно обнаруживаются за 5–10 минут, при нагрузке дольше. Быстрые сборы между снимками могут не попасть в оповещение. Таймеры с неизвестными сроками и непроверенные события не обещаются.
- В тихие часы уведомления не отправляются; после них проверяется свежая ферма, уже собранное не присылается.
- Общие расчёты берутся из готового движка сайта, а не переопределяются в Python. `readiness/engine.mjs` — сгенерированный автономный модуль из зафиксированной версии GoblinCodex. Для обновления: установить зависимости точной рабочей копии сайта, выполнить `node scripts/sync_readiness.mjs ../goblincodex <40-символьный SHA>` и прогнать тесты. Требуется Node 22+ (в Docker включён).
- Флаг `FARM_NOTIFICATIONS_ENABLED=false` отключает и меню, и фоновые проверки без удаления настроек. Сама подписка всегда добровольная.

## Restricted pilot

This version hard-locks `PILOT_RELEASE=True` to farm #62559 and the dev URL: the
Mini App, commands, worker and menu are restricted to the already-bound
Telegram administrator of the selected farm. Other users keep their current
menu and receive no farm readiness messages. Runtime environment cannot broaden the allowlist or change the pilot URL. Public rollout requires a separately approved code release removing the pilot guard.

## Telegram Mini App

- Личный кабинет сайта работает через внутренний `POST http://goblin-bot:8088/miniapp/account` (в общей Docker-сети, без проброса внешнего порта).
- Telegram `initData` проверяется HMAC-SHA256 токеном бота, с ограничением времени и запретом дублирующихся полей. Пользователь определяется только подписанным Telegram ID, настройки сохраняются по существующей привязке фермы. Токен не передаётся сайту, initData не логируется.
- `MINIAPP_URL=https://sfl.goblincodex.fun/miniapp` после выпуска сайта включает кнопку личного кабинета и меню бота; в пилоте пустое значение использует dev URL, при публичном выпуске URL задаётся явно. `MINIAPP_API_ENABLED=false` отключает внутренний HTTP API.
- Настройки уведомлений общие для Mini App и команды /farm_notify. Версия записи защищает от перезаписи параллельного изменения.

## Стек

- Python 3.13, aiogram 3, asyncpg
- PostgreSQL (общая БД `sfl` с другими сервисами проекта)
- Docker / Docker Compose

## Структура

```
goblin-bot/
├── shared/      — конфиг, слой БД, доступ к SFL/Graph API (переиспользуется ботом и jobs)
├── bot/         — Telegram-бот (handlers, channel, subscriber_notify, sfl_api, throttle)
├── jobs/        — фоновые задачи (лидерборды, уведомления)
├── migrations/  — SQL-миграции БД sfl, по порядку номеров
├── tests/       — pytest
├── Dockerfile, docker-compose.yml, requirements.txt
└── .env.example
```

## Локальный запуск

1. Применить миграции к БД `sfl`: `python -m shared.migrate` (применяет только новые, учёт в таблице `goblin_bot_migrations` — не `schema_migrations`, она в общей БД занята другим сервисом). На сервере это делает одноразовый сервис `migrate` в `docker-compose.yml` — бот стартует только после его успешного завершения, руками миграции применять не нужно.
2. `cp .env.example .env` → заполнить токены, ключи, пароль БД (см. комментарии в файле).
3. `pip install -r requirements.txt`
4. `python -m bot.main` (или `docker compose up --build`)

## Тесты

```
pip install -r requirements-dev.txt
pytest
```

## Деплой

GHCR + GitHub Actions ([.github/workflows/deploy.yml](.github/workflows/deploy.yml)) → стек в Portainer на сети `shared-net`. Подробности — в комментариях к `docker-compose.yml`.


### Быстрые уведомления и масштабирование (закрытый пилот)

* Fast mode: known timers are evaluated locally every 15 seconds, with a bounded 256-farm projection cache. A prediction from a recent live snapshot is labelled explicitly, never duplicated on subsequent confirmation. A snapshot older than five minutes cannot generate predictions.
* Active pilot farms may request a fresh shared-collector snapshot once per two minutes, otherwise once per five minutes. Checks remain behind the collector's global limiter; queue pressure limits new requests. This is intentionally locked to farm 62559 and is not a public-scale poll policy. Strict mode sends only confirmed events.
* All ten additional routine categories are opt-in. Daily work uses UTC-day/visit deduplication, and profitable deliveries always require exact snapshot matching and historical prices.
* Routine engine generated from the same verified site tree via scripts/sync_routine.mjs. A future batched collector may explicitly mark `_collector.source=community_batch` and `observedAt` (matching the cache timestamp). Nightly snapshots never qualify for notifications.
* Public rollout requires an adaptive shared scheduler, per-IP budget and bounded batching. Official Community API POST /community/getFarms supports up to 100 selected IDs but is deprecated; use small batches with partial-result handling and a safe single-fetch fallback, not a bypass of API limits.
* Weather is opt-in: warnings within two hours and at event start. The pinned site readiness bundle applies weather windows and known server-selected locks. A fast notification never uses a snapshot taken before a weather boundary; blocked/uncertain targets require fresh confirmation. Stored honey attachment rates already include weather.


### Групповые уведомления о событиях Sunflower Land

Используют только кэш sfl-collector внутри shared-net: `/sfl/calendar/current`
и `/sfl/love-island/current`. Прямых запросов к игровому API нет.
Отправка исключительно в настроенную тему Sunflower Land
(`REPOST_CHAT_ID`, `REPOST_SUNFLOWERLAND_TOPIC_ID`), без запасного чата.
Все три категории по умолчанию выключены. Администратор управляет ими в личке:
- `/group_weather on|off` — за 2 часа до погодного события, без повтора при старте; двойные доставки — за 12 часов и при старте;
- `/group_love_island on|off` — за 10 минут до открытия и при открытии;
- `/group_love_shop on|off` — показывать сменные товары в обоих уведомлениях каждого открытия. После успешной отправки «Остров открыт» бот удаляет своё предыдущее предупреждение этого же окна. Отдельных публикаций витрины нет..

Проверка раз в минуту; для окон требуется снимок не старше 3 часов.
Время в объявлениях — МСК. Прогноз основан на консенсусе топовых ферм и
может отличаться в зависимости от острова. Повторные сообщения после рестарта
блокируются атомарной записью в существующую таблицу bot_settings.
