from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock

import pytest

from jobs import group_game_notifications as job
from bot import handlers

NOW = datetime(2026, 12, 30, 12, tzinfo=timezone.utc)
def stamp(offset=0):
    return (NOW + timedelta(minutes=offset)).isoformat()

def calendar(start=15, end=1455):
    return {"taken_at":stamp(-20),"weather_taken_at":stamp(-20),"events":[
        {"name":"greatFreeze","weather":True,"starts_at":stamp(start),"ends_at":stamp(end)},
        {"name":"greatFreeze","weather":True,"starts_at":stamp(start),"ends_at":stamp(end)},
        {"name":"unknown","weather":True,"starts_at":stamp(start),"ends_at":stamp(end)},
    ]}

def island(start=7, end=37):
    return {"taken_at":stamp(-30),"windows":[{"opens_at":stamp(start),"closes_at":stamp(end)}],
            "shop":{"date":NOW.date().isoformat(),"taken_at":stamp(-30),"items":[
                {"name":"Pet Egg","cost":{"items":{"Love Charm":10000}}},
                {"name":"<unsafe>","cost":{"items":{"Love Charm":"1500"}}}
            ]}}

def test_weather_only_before_start_and_dedup():
    [soon] = job.weather_notices(calendar(),NOW)
    assert soon.key.endswith(":soon") and "Thaw Stone" in soon.text
    assert "Прогноз может отличаться" in soon.text
    assert not job.weather_notices(calendar(-15),NOW)
    assert not job.weather_notices(calendar(0),NOW)
    assert not job.weather_notices(calendar(121),NOW)
    assert not job.weather_notices(calendar(-121),NOW)
    assert not job.weather_notices({**calendar(),"weather_taken_at":stamp(-181)},NOW)
    assert not job.weather_notices(calendar(-60,-1),NOW)

def test_calendar_overlays_use_utc_day():
    midnight = NOW.replace(hour=0)
    data = {"taken_at":stamp(-30),"events":[
        {"name":"doubleDelivery","starts_at":midnight.isoformat()},
        {"name":"fullMoon","starts_at":(midnight+timedelta(days=1)).isoformat()}
    ]}
    rows = job.weather_notices(data, midnight + timedelta(minutes=15))
    # Future snapshot cannot be trusted.
    assert not rows
    data["taken_at"] = midnight.isoformat()
    assert not job.weather_notices(data, midnight+timedelta(minutes=15))
    data["taken_at"] = (midnight-timedelta(hours=1)).isoformat()
    [row] = job.weather_notices(data, midnight-timedelta(minutes=30))
    assert "Двойные доставки" in row.text

def test_double_deliveries_twelve_hours_and_start_only():
    start = NOW.replace(hour=0) + timedelta(days=1)
    event = {"name":"doubleDelivery","starts_at":start.isoformat()}
    def notices(offset):
        now = start + timedelta(minutes=offset)
        return job.weather_notices({"taken_at":now.isoformat(),"events":[event,event]},now)
    assert not notices(-721)
    [soon] = notices(-720)
    assert soon.key.endswith(":soon") and "через 12 ч" in soon.text
    assert "05:00" not in soon.text  # displayed in Moscow, not caller timezone
    assert "03:00 МСК" in soon.text
    assert notices(-1)[0].key == soon.key
    [active] = notices(0)
    assert active.key.endswith(":active") and "уже начались" in active.text
    assert notices(9)[0].key == active.key
    assert not notices(10)
    assert not notices(1440)
    assert soon.key != active.key
    # Global overlays such as Full Moon keep the ordinary two-hour rule.
    moon = {**event,"name":"fullMoon"}
    assert not job.weather_notices({"taken_at":NOW.isoformat(),"events":[moon]},NOW)
    stale = start-timedelta(hours=4)
    assert not job.weather_notices({"taken_at":stale.isoformat(),"events":[event]},start)

def test_island_windows_and_shop():
    soon, shop = job.island_notices(island(),NOW)
    assert soon.key.endswith(":soon") and "15:07 МСК" in soon.text and "через 7 мин" in soon.text
    assert "Остров закрыт" in shop.text and "через 7 мин" in shop.text
    assert "Pet Egg" not in shop.text and "10000 Love Charm" not in shop.text
    assert "1500 Love Charm" in shop.text and "&lt;unsafe&gt;" in shop.text
    [active] = job.island_notices(island(-1,29),NOW,shop=False)
    assert active.key.endswith(":active") and "Остров любви открыт!" in active.text
    assert job.island_notices(island(0,30),NOW,shop=False)[0].key.endswith(":active")
    assert not job.island_notices(island(-2,28),NOW,shop=False)
    assert not job.island_notices(island(-6,24),NOW,shop=False)
    assert not job.island_notices(island(11,41),NOW,shop=False)
    assert not job.island_notices({**island(),"taken_at":stamp(-181)},NOW,shop=False)
    assert not job.island_notices({"shop":{**island()["shop"],"date":"2026-12-29"}},NOW,openings=False)
    assert not job.island_notices(island(),NOW,openings=False,shop=False)

@pytest.mark.asyncio
async def test_default_off_no_network(monkeypatch):
    monkeypatch.setattr(job,"target",lambda:(-100,42))
    monkeypatch.setattr(job.bot_settings,"get_bool",AsyncMock(return_value=False))
    client=MagicMock(get=AsyncMock())
    bot=MagicMock(send_message=AsyncMock())
    await job.run_once(bot,client,NOW)
    client.get.assert_not_awaited()
    bot.send_message.assert_not_awaited()

@pytest.mark.asyncio
async def test_durable_reservation_and_target(monkeypatch):
    pool=MagicMock(fetchval=AsyncMock(side_effect=["key",None]),execute=AsyncMock())
    monkeypatch.setattr(job.db,"get_pool",AsyncMock(return_value=pool))
    bot=MagicMock(send_message=AsyncMock())
    notice=job.island_notices(island(),NOW)[0]
    assert await job.deliver(bot,notice,(-100,42),job.ISLAND_KEY)
    assert not await job.deliver(bot,notice,(-100,42),job.ISLAND_KEY)
    bot.send_message.assert_awaited_once_with(-100,notice.text,message_thread_id=42)
    assert pool.fetchval.await_args_list[0].args[1:]==pool.fetchval.await_args_list[1].args[1:]
    assert "ON CONFLICT" in pool.fetchval.await_args.args[0]

@pytest.mark.asyncio
async def test_group_settings_admin_and_topic(monkeypatch):
    monkeypatch.setattr(handlers.config,"ADMIN_TELEGRAM_IDS",{1})
    monkeypatch.setattr(job,"target",lambda:None)
    setter=AsyncMock()
    monkeypatch.setattr(handlers.bot_settings,"set_bool",setter)
    message=MagicMock(text="/group_weather on",answer=AsyncMock())
    message.from_user.id=2
    await handlers.group_game_notify_toggle(message)
    setter.assert_not_awaited()
    message.answer.assert_not_awaited()
    message.from_user.id=1
    await handlers.group_game_notify_toggle(message)
    setter.assert_not_awaited()
    assert "не включена" in message.answer.await_args.args[0]
    monkeypatch.setattr(job,"target",lambda:(-100,42))
    await handlers.group_game_notify_toggle(message)
    setter.assert_awaited_once_with(job.WEATHER_KEY,True)

@pytest.mark.asyncio
async def test_weather_failure_does_not_block_island(monkeypatch):
    monkeypatch.setattr(job,"target",lambda:(-100,42))
    monkeypatch.setattr(job.bot_settings,"get_bool",AsyncMock(side_effect=[True,True,False]))
    fetcher=AsyncMock(side_effect=[RuntimeError("weather unavailable"),island()])
    sender=AsyncMock(return_value=True)
    monkeypatch.setattr(job,"fetch",fetcher)
    monkeypatch.setattr(job,"deliver",sender)
    client=MagicMock()
    bot=MagicMock()
    await job.run_once(bot,client,NOW)
    sender.assert_awaited_once()
    assert sender.await_args.args[1].key.endswith(":soon")
    assert sender.await_args.args[3]==job.ISLAND_KEY

@pytest.mark.asyncio
async def test_ambiguous_delivery_never_releases_reservation(monkeypatch):
    pool=MagicMock(fetchval=AsyncMock(return_value="key"),execute=AsyncMock())
    monkeypatch.setattr(job.db,"get_pool",AsyncMock(return_value=pool))
    bot=MagicMock(send_message=AsyncMock(side_effect=TimeoutError()))
    notice=job.island_notices(island(),NOW)[0]
    assert not await job.deliver(bot,notice,(-100,42),job.ISLAND_KEY)
    pool.execute.assert_not_awaited()

def test_shop_shows_open_and_next_window_without_extra_notice():
    _, shop = job.island_notices(island(-1,29),NOW)
    assert shop.key == "love-island:shop:2026-12-30"
    assert "Остров открыт" in shop.text and "через 29 мин" in shop.text and "15:29 МСК" in shop.text
    [shop] = job.island_notices(island(456,486),NOW)
    assert "Остров закрыт" in shop.text and "через 7 ч 36 мин" in shop.text and "22:36 МСК" in shop.text
    [shop] = job.island_notices({**island(),"taken_at":stamp(-181)},NOW)
    assert "неизвестно" in shop.text and "Остров закрыт" not in shop.text and "Остров открыт" not in shop.text
    [shop] = job.island_notices({**island(),"windows":[]},NOW)
    assert "неизвестно" in shop.text
    assert job.duration_text(timedelta(seconds=1))=="1 мин"


def test_permanent_pet_egg_omitted_from_rotating_shop():
    data=island()
    data["shop"]["items"]=[{"name":"Pet Egg","cost":{"items":{"Love Charm":10000}}}]
    assert not job.island_notices(data,NOW,openings=False)


@pytest.mark.asyncio
async def test_rotation_never_posts_outside_opening_window(monkeypatch):
    monkeypatch.setattr(job,"target",lambda:(-100,42))
    monkeypatch.setattr(job.bot_settings,"get_bool",AsyncMock(side_effect=[False,True,True]))
    monkeypatch.setattr(job,"fetch",AsyncMock(return_value=island(200,230)))
    sender=AsyncMock()
    monkeypatch.setattr(job,"deliver",sender)
    await job.run_once(MagicMock(),MagicMock(),NOW)
    sender.assert_not_awaited()


@pytest.mark.asyncio
async def test_both_notices_include_rotation_and_delete_only_matching_warning(monkeypatch):
    destination=(-100,42)
    soon,rotation=job.island_notices(island(),NOW)
    later=NOW+timedelta(minutes=7)
    active=job.island_notices(island(),later,shop=False)[0]
    assert soon.key.rsplit(":",1)[0]==active.key.rsplit(":",1)[0]
    bot=MagicMock(send_message=AsyncMock(side_effect=[MagicMock(message_id=123),MagicMock(message_id=124)]),delete_message=AsyncMock(return_value=True))
    pool=MagicMock(fetchval=AsyncMock(side_effect=["key","key","123"]),execute=AsyncMock())
    monkeypatch.setattr(job.db,"get_pool",AsyncMock(return_value=pool))
    assert await job.deliver(bot,soon,destination,job.ISLAND_KEY,extra=rotation)
    assert await job.deliver(bot,active,destination,job.ISLAND_KEY,extra=rotation)
    assert await job.cleanup_superseded(bot,destination,later)
    first,second=[c.args[1] for c in bot.send_message.await_args_list]
    assert all("Витрина дня" in text and "1500 Love Charm" in text and "Pet Egg" not in text for text in (first,second))
    assert "Остров любви открыт!" in second
    bot.delete_message.assert_awaited_once_with(chat_id=-100,message_id=123)
    assert pool.execute.await_args_list[0].args[2:]==(job.message_key(destination,soon.key),"123")
    assert pool.fetchval.await_args_list[-1].args[1:]==(job.message_key(destination,soon.key),job.delivery_key(destination,active.key))


@pytest.mark.asyncio
async def test_no_deletion_without_confirmed_opening(monkeypatch):
    pool=MagicMock(fetchval=AsyncMock(return_value=None),execute=AsyncMock())
    monkeypatch.setattr(job.db,"get_pool",AsyncMock(return_value=pool))
    bot=MagicMock(delete_message=AsyncMock())
    assert not await job.cleanup_superseded(bot,(-100,42),NOW)
    bot.delete_message.assert_not_awaited()
    assert "value='sent'" in pool.fetchval.await_args.args[0]


@pytest.mark.asyncio
async def test_first_notice_attaches_rotation_without_standalone(monkeypatch):
    monkeypatch.setattr(job,"target",lambda:(-100,42))
    monkeypatch.setattr(job.bot_settings,"get_bool",AsyncMock(side_effect=[False,True,True]))
    monkeypatch.setattr(job,"fetch",AsyncMock(return_value=island()))
    sender=AsyncMock(return_value=True)
    monkeypatch.setattr(job,"deliver",sender)
    await job.run_once(MagicMock(),MagicMock(),NOW)
    sender.assert_awaited_once()
    assert sender.await_args.args[1].key.endswith(":soon")
    assert sender.await_args.kwargs["extra"].key==f"love-island:shop:{NOW.date().isoformat()}"

@pytest.mark.asyncio
async def test_real_postgres_opening_replaces_warning_and_keeps_rotation(monkeypatch):
    import os
    import asyncpg
    dsn=os.getenv("SOCIAL_REMINDER_TEST_DSN")
    if not dsn:
        pytest.skip("isolated PostgreSQL not configured")
    conn=await asyncpg.connect(dsn)
    try:
        await conn.execute("""
            CREATE TEMP TABLE bot_settings(key text PRIMARY KEY,value text NOT NULL,updated_at timestamptz NOT NULL DEFAULT now());
            INSERT INTO bot_settings(key,value) VALUES ('group_love_island_enabled','true'),('group_love_shop_enabled','true');
        """)
        monkeypatch.setattr(job.db,"get_pool",AsyncMock(return_value=conn))
        bot=MagicMock(send_message=AsyncMock(side_effect=[MagicMock(message_id=123),MagicMock(message_id=124)]),delete_message=AsyncMock(return_value=True))
        soon,rotation=job.island_notices(island(),NOW)
        later=NOW+timedelta(minutes=7)
        active=job.island_notices(island(),later,shop=False)[0]
        dest=(-100,42)
        assert await job.deliver(bot,soon,dest,job.ISLAND_KEY,extra=rotation)
        assert not await job.cleanup_superseded(bot,dest,later)
        assert not await job.deliver(bot,soon,dest,job.ISLAND_KEY,extra=rotation)
        assert await job.deliver(bot,active,dest,job.ISLAND_KEY,extra=rotation)
        assert await job.cleanup_superseded(bot,dest,later)
        assert not await job.cleanup_superseded(bot,dest,later)
        assert await conn.fetchval("SELECT count(*) FROM bot_settings WHERE value='sent'")==3
        assert await conn.fetchval("SELECT value FROM bot_settings WHERE key=$1",job.message_key(dest,soon.key))=="deleted"
        first,second=[c.args[1] for c in bot.send_message.await_args_list]
        assert "Витрина дня" in first and "Витрина дня" in second
        bot.delete_message.assert_awaited_once_with(chat_id=-100,message_id=123)
    finally:
        await conn.close()
