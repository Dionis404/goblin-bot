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

def test_island_windows_and_shop():
    soon, shop = job.island_notices(island(),NOW)
    assert soon.key.endswith(":soon") and "15:07 МСК" in soon.text and "через 7 мин" in soon.text
    assert "Остров закрыт" in shop.text and "через 7 мин" in shop.text
    assert "Pet Egg" not in shop.text and "10000 Love Charm" not in shop.text
    assert "1500 Love Charm" in shop.text and "&lt;unsafe&gt;" in shop.text
    assert not job.island_notices(island(-1,29),NOW,shop=False)
    assert not job.island_notices(island(0,30),NOW,shop=False)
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
    [shop] = job.island_notices(island(-1,29),NOW)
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
