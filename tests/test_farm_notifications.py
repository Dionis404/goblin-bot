from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock

import pytest

from bot import farm_notifications as ui
from jobs import farm_notifications as job
from shared import farm_notifications as prefs

@pytest.fixture(autouse=True)
def public_mode_for_existing_tests(monkeypatch):
    monkeypatch.setattr(job.config,"FARM_FEATURE_PUBLIC",True)
    job.PROJECT_CACHE.clear()


NOW = datetime(2026,12,28,12,0,tzinfo=timezone.utc)
MS = int(NOW.timestamp()*1000)


def timer(**overrides):
    return {"group":"crops","name":"Wheat","label":"Пшеница","at":MS-1000,
            "count":6,"quantity":7.8,"quantityType":"exact","approx":True,**overrides}


def record(**overrides):
    return {"telegram_id":1,"farm_id":62559,"revision":0,"enabled":True,
            "categories":list(prefs.DEFAULT_CATEGORIES),"utc_offset":300,"quiet_start":None,"quiet_end":None,
            "notified":{},"last_snapshot_at":None,"last_requested_at":None,
            "captured_at":NOW,"data":{"id":62559,"updatedAt":"2026-12-28T11:57:00Z","farm":{}},**overrides}


def test_quiet_cross_midnight():
    now=datetime(2026,12,28,19,30,tzinfo=timezone.utc) # UTC+5 / 00:30
    assert prefs.quiet_until(now,300,23*60,8*60)==datetime(2026,12,29,3,0,tzinfo=timezone.utc)
    assert prefs.quiet_until(NOW,300,23*60,8*60) is None
    assert prefs.quiet_until(NOW,0,11*60,13*60)==NOW+timedelta(hours=1)
    assert prefs.quiet_until(NOW,0,None,None) is None


@pytest.mark.parametrize("text,expected",[
    ("00:00 08:00 +05:00",(0,480,300)),
    ("23:30 07:15 -03:30",(1410,435,-210)),
    ("off",(None,None,None)),
])
def test_parse_quiet(text,expected):
    assert ui.parse_quiet(text)==expected


@pytest.mark.parametrize("text",["24:00 08:00 +05:00","00:00 00:00 +05:00","00:00 08:00 +14:30","00:00 08:60 +05:00","bad"])
def test_invalid_quiet(text):
    with pytest.raises(ValueError):ui.parse_quiet(text)


def test_categories_and_timer_freshness():
    rows=[timer(),timer(group="mining",name="Salt",label="Соль",at=0),
          timer(group="production",name="Honey",facility="Beehive",at=MS+10000),
          timer(at=None),timer(group="production",action="Остров закроется"),
          timer(group="production",name="Fish",facility="Aging Rack",at=0)]
    events,next_at=job.get_events(rows,{"crops","salt","honey","ferment","other"},NOW)
    assert {r["category"] for r in events.values()}=={"crops","salt","ferment"}
    assert next_at==MS+10000
    events,_=job.get_events(rows,{"salt"},NOW)
    assert len(events)==1


def test_repeated_snapshot_and_new_cycle_even_same_count():
    events,_=job.get_events([timer()],{"crops"},NOW)
    delta,state=job.new_events(events,{})
    assert delta[0]["count"]==6
    assert job.new_events(events,state)[0]==[]
    # Partial collect reduces visible bucket, but a new crop with a different
    # planting cycle can notify even if total count remains the same.
    events2,_=job.get_events([timer(count=3),timer(at=MS,count=3)],{"crops"},NOW)
    delta,state2=job.new_events(events2,state)
    assert len(delta)==1 and delta[0]["count"]==3
    assert job.new_events(events2,state2)[0]==[]


def test_no_fabricated_partial_quantity():
    first,_=job.get_events([timer(count=4,quantity=4.4)],{"crops"},NOW)
    _,state=job.new_events(first,{})
    later,_=job.get_events([timer(count=6,quantity=6.9)],{"crops"},NOW)
    events,_=job.new_events(later,state)
    assert events[0]["count"]==2 and events[0]["quantity"] is None


def test_nightly_wrapper_not_live():
    assert not job.live_snapshot({"id":62559,"farm":{}})
    assert job.live_snapshot(record()["data"])


def test_menu_and_safe_message():
    text,keyboard=ui.settings_view(record())
    assert "33" in text
    assert sum((button.callback_data or "").startswith("farm_notify:cat:")
               for row in keyboard.inline_keyboard for button in row)==33
    events,_=job.get_events([timer(label="<Wheat>")],{"crops"},NOW)
    new,_=job.new_events(events,{})
    text=job.notification_text(62559,new,NOW,300)
    assert "&lt;Wheat&gt;" in text and "7,8" in text
    assert "codex/farms?id=62559" not in text and "проверено" not in text


@pytest.mark.asyncio
async def test_real_bundled_engine_and_no_future_alert():
    farm={"inventory":{},"crops":{
        "1":{"x":0,"y":0,"crop":{"name":"Wheat","plantedAt":MS-7200000,"baseDurationMs":3600000,"amount":1.3}},
        "2":{"x":1,"y":0,"crop":{"name":"Wheat","plantedAt":MS-1800000,"baseDurationMs":3600000,"amount":1.4}}},
        "trees":{"1":{"x":2,"y":0,"wood":{"choppedAt":MS-4*3600000,"baseDurationMs":2*3600000,"amount":2}}},
        "greenhouse":{"pots":{"1":{"plant":{"name":"Rice","plantedAt":MS-7200000,"baseDurationMs":3600000,"amount":1}}}},
        "buildings":{"Compost Bin":[{"coordinates":{"x":1,"y":1},"producing":{"readyAt":MS-1000,"items":{"Earthworm":5}}}]}}
    rows=await job.project({"id":62559,"farm":farm},NOW)
    events,nearest=job.get_events(rows,set(prefs.CATEGORIES),NOW)
    assert nearest==MS+1800000
    assert {r["category"] for r in events.values()} >= {"crops","mining","greenhouse","compost"}
    assert sum(r["count"] for r in events.values() if r["category"]=="crops")==1
    assert all(r["quantity"] is None or r["quantity"]>=0 for r in events.values())
    # Due timestamp preserved, not flattened to zero as in web dashboard.
    assert any(str(MS-3600000) in key for key in events)


@pytest.mark.asyncio
async def test_worker_stale_enqueues_without_sending(monkeypatch):
    conn=MagicMock(fetchval=AsyncMock(return_value=0),execute=AsyncMock())
    bot=MagicMock(send_message=AsyncMock())
    monkeypatch.setattr(job,"project",AsyncMock(side_effect=AssertionError("must not project stale")))
    row=record(captured_at=NOW-timedelta(minutes=11))
    assert await job.handle_row(conn,bot,row,NOW,2)==1
    assert any("INSERT INTO farm_refresh_queue" in call.args[0] for call in conn.execute.await_args_list)
    bot.send_message.assert_not_awaited()


@pytest.mark.asyncio
async def test_worker_quiet_and_disabled_categories(monkeypatch):
    conn=MagicMock(fetchval=AsyncMock(),execute=AsyncMock())
    bot=MagicMock(send_message=AsyncMock())
    monkeypatch.setattr(job,"project",AsyncMock(side_effect=AssertionError("must not project in quiet")))
    assert await job.handle_row(conn,bot,record(quiet_start=16*60,quiet_end=18*60),NOW,2)==0
    assert await job.handle_row(conn,bot,record(categories=[]),NOW,2)==0
    bot.send_message.assert_not_awaited()
    conn.fetchval.assert_not_awaited()


@pytest.mark.asyncio
async def test_worker_send_once_persist_and_same_snapshot(monkeypatch):
    conn=MagicMock(fetchval=AsyncMock(return_value=1),execute=AsyncMock())
    bot=MagicMock(send_message=AsyncMock())
    monkeypatch.setattr(job,"project",AsyncMock(return_value=[timer()]))
    row=record()
    assert await job.handle_row(conn,bot,row,NOW,2)==0
    bot.send_message.assert_awaited_once()
    assert bot.send_message.await_args.kwargs.get("reply_markup") is None
    reserved=conn.fetchval.await_args.args
    assert reserved[3] and reserved[4]==NOW
    # New worker/restart picks up persisted state.
    row=record(captured_at=NOW+timedelta(minutes=1),last_snapshot_at=NOW,notified=reserved[3])
    await job.handle_row(conn,bot,row,NOW+timedelta(minutes=1),2)
    assert bot.send_message.await_count==1


@pytest.mark.asyncio
async def test_worker_revision_change_invalidates_send(monkeypatch):
    conn=MagicMock(fetchval=AsyncMock(return_value=None),execute=AsyncMock())
    bot=MagicMock(send_message=AsyncMock())
    monkeypatch.setattr(job,"project",AsyncMock(return_value=[timer()]))
    await job.handle_row(conn,bot,record(),NOW,2)
    bot.send_message.assert_not_awaited()


@pytest.mark.asyncio
async def test_unbound_command_does_not_subscribe(monkeypatch):
    monkeypatch.setattr(ui.config,"FARM_NOTIFICATIONS_ENABLED",True)
    monkeypatch.setattr(ui,"allowed_farmer",AsyncMock(return_value=None))
    monkeypatch.setattr(prefs,"get_settings",AsyncMock(return_value=None))
    message=MagicMock(answer=AsyncMock())
    message.from_user.id=123
    await ui.cmd_farm_notify(message)
    assert "/start" in message.answer.await_args.args[0]


def delivery_payload(**changes):
    return {"status":"ready","capturedAt":NOW.isoformat(),"orders":[
        {"npc":"betty","readyAt":MS-1000,"items":[{"name":"Wood","required":10}],
         "profit":.3,"reward":.5,"cost":.2,**changes}]}


def test_only_verified_profitable_delivery():
    raw=timer(group="deliveries",name="betty",facility=None,action="Сдать заказ")
    assert job.get_events([raw],{"deliveries"},NOW)==({},None)
    rows=job.profitable_delivery_rows(delivery_payload(),NOW)
    assert rows and rows[0]["profit"]==.3
    assert job.profitable_delivery_rows(delivery_payload(profit=-.1),NOW) is None
    assert job.profitable_delivery_rows(delivery_payload(profit=.4),NOW) is None  # inconsistent cost
    assert job.profitable_delivery_rows(delivery_payload(readyAt=MS+1000),NOW) is None
    assert job.profitable_delivery_rows(delivery_payload(),NOW+timedelta(seconds=1)) is None
    assert job.profitable_delivery_rows({"status":"ready","capturedAt":NOW.isoformat(),"orders":[]},NOW)==[]
    events,_=job.get_events(rows,{"deliveries"},NOW)
    new,state=job.new_events(events,{})
    text=job.notification_text(62559,new,NOW,300)
    assert "Выгодные доставки" in text and "+0,3 FLOWER" in text and "10 Wood" in text
    assert "Нашёл доставки" in text and "https://" not in text
    # Change in market profit does not send the same order again.
    rows2=job.profitable_delivery_rows(delivery_payload(profit=.4,reward=.6),NOW)
    updated,_=job.get_events(rows2,{"deliveries"},NOW)
    assert job.new_events(updated,state)[0]==[]


@pytest.mark.asyncio
async def test_delivery_pricing_failed_preserves_notified(monkeypatch):
    conn=MagicMock(fetchval=AsyncMock(return_value=1),execute=AsyncMock())
    bot=MagicMock(send_message=AsyncMock())
    monkeypatch.setattr(job,"project",AsyncMock(return_value=[timer(group="deliveries",name="betty")]))
    monkeypatch.setattr(job,"fetch_profitable_deliveries",AsyncMock(return_value=None))
    events,_=job.get_events(job.profitable_delivery_rows(delivery_payload(),NOW),{"deliveries"},NOW)
    _,state=job.new_events(events,{})
    await job.handle_row(conn,bot,record(categories=["deliveries"],notified=state),NOW,1)
    bot.send_message.assert_not_awaited()
    assert conn.fetchval.await_args.args[3]==state


@pytest.mark.asyncio
async def test_worker_must_use_post_quiet_snapshot(monkeypatch):
    conn=MagicMock(fetchval=AsyncMock(return_value=0),execute=AsyncMock())
    bot=MagicMock(send_message=AsyncMock())
    monkeypatch.setattr(job,"project",AsyncMock(side_effect=AssertionError("pre-quiet snapshot cannot alert")))
    # UTC+5 / 17:00 just after silence ended. Snapshot at 16:58.
    old=record(captured_at=NOW-timedelta(minutes=2),quiet_start=8*60,quiet_end=17*60)
    assert await job.handle_row(conn,bot,old,NOW,1)==1
    assert any("INSERT INTO farm_refresh_queue" in call.args[0] for call in conn.execute.await_args_list)
    bot.send_message.assert_not_awaited()

@pytest.mark.asyncio
async def test_fast_timer_notifies_at_due_from_same_snapshot(monkeypatch):
    conn=MagicMock(fetchval=AsyncMock(return_value=1),execute=AsyncMock())
    bot=MagicMock(send_message=AsyncMock())
    due=NOW+timedelta(seconds=45)
    future=timer(at=int(due.timestamp()*1000),count=3)
    monkeypatch.setattr(job,"project",AsyncMock(return_value=[future]))
    row=record(fast_mode=True,categories=["crops"])
    assert await job.handle_row(conn,bot,row,NOW,1)==0
    bot.send_message.assert_not_awaited()
    args=conn.fetchval.await_args.args
    assert args[5]==due  # wakes at timer, not after five minutes
    row=record(fast_mode=True,categories=["crops"],last_snapshot_at=NOW,notified=args[3])
    await job.handle_row(conn,bot,row,due,1)
    bot.send_message.assert_awaited_once()
    assert "Загляни на грядки" in bot.send_message.await_args.args[1]
    assert "по таймеру" not in bot.send_message.await_args.args[1]
    state=conn.fetchval.await_args.args[3]
    assert len(state)==1
    # Fresh confirmation with same timer must not send a duplicate.
    row=record(fast_mode=True,categories=["crops"],last_snapshot_at=NOW,notified=state,captured_at=due+timedelta(seconds=15))
    await job.handle_row(conn,bot,row,due+timedelta(seconds=15),1)
    assert bot.send_message.await_count==1

@pytest.mark.asyncio
async def test_fast_pilot_queue_two_minute_floor_and_budget(monkeypatch):
    conn=MagicMock(fetchval=AsyncMock(return_value=0),execute=AsyncMock())
    bot=MagicMock(send_message=AsyncMock())
    monkeypatch.setattr(job,"project",AsyncMock(return_value=[timer(at=MS-1000)]))
    old=NOW-timedelta(minutes=2)
    row=record(fast_mode=True,categories=["crops"],captured_at=old,last_snapshot_at=old)
    assert await job.handle_row(conn,bot,row,NOW,1)==1
    assert any("INSERT INTO farm_refresh_queue" in c.args[0] for c in conn.execute.await_args_list)
    conn.execute.reset_mock()
    await job.handle_row(conn,bot,{**row,"last_requested_at":NOW-timedelta(seconds=45)},NOW,1)
    assert not any("INSERT INTO farm_refresh_queue" in c.args[0] for c in conn.execute.await_args_list)
    conn.execute.reset_mock()
    await job.handle_row(conn,bot,row,NOW,0)
    assert not any("INSERT INTO farm_refresh_queue" in c.args[0] for c in conn.execute.await_args_list)

@pytest.mark.asyncio
async def test_fast_never_predicts_from_stale_or_before_quiet(monkeypatch):
    conn=MagicMock(fetchval=AsyncMock(return_value=0),execute=AsyncMock())
    bot=MagicMock(send_message=AsyncMock())
    monkeypatch.setattr(job,"project",AsyncMock(side_effect=AssertionError("stale/pre-quiet data")))
    await job.handle_row(conn,bot,record(fast_mode=True,captured_at=NOW-timedelta(minutes=6)),NOW,1)
    await job.handle_row(conn,bot,record(fast_mode=True,captured_at=NOW-timedelta(minutes=1),quiet_start=8*60,quiet_end=17*60),NOW,1)
    bot.send_message.assert_not_awaited()

def test_fast_never_forecasts_daily_or_deliveries():
    future=timer(group="production",name="Bud Box",facility="Bud Box",at=MS+1000,action="Открыть сундук")
    events,_=job.get_events([future],{"other"},NOW,NOW+timedelta(seconds=20))
    assert not events

@pytest.mark.asyncio
async def test_sleeping_farm_does_not_use_fast_refresh(monkeypatch):
    conn=MagicMock(fetchval=AsyncMock(return_value=1),execute=AsyncMock())
    bot=MagicMock(send_message=AsyncMock())
    monkeypatch.setattr(job,"project",AsyncMock(return_value=[timer(at=MS+3600000)]))
    old=NOW-timedelta(minutes=2)
    assert await job.handle_row(conn,bot,record(fast_mode=True,captured_at=old,last_snapshot_at=old,categories=["crops"]),NOW,1)==0
    assert not any("INSERT INTO farm_refresh_queue" in c.args[0] for c in conn.execute.await_args_list)

def test_batch_provenance_never_confuses_nightly_dump():
    batch={"id":62559,"farm":{},"_collector":{"source":"community_batch","observedAt":NOW.isoformat()}}
    assert job.live_snapshot(batch,NOW)
    assert not job.live_snapshot(batch,NOW+timedelta(seconds=31))
    assert not job.live_snapshot(batch,None)
    assert not job.live_snapshot({**batch,"_collector":{"source":"nightly","observedAt":NOW.isoformat()}},NOW)
    assert not job.live_snapshot({"id":62559,"farm":{}},NOW)


def test_routine_dedup_never_repeats_after_pet_sleep_or_count_change():
    until=MS+3600000
    row={"category":"pet_fetch","key":"pet:a","label":"Barkley","action":"Добыча","count":1,"at":MS-1000,"validUntil":until}
    rows=job.routine_rows([row],NOW)
    events,_=job.get_events(rows,{"pet_fetch"},NOW)
    first,state=job.new_events(events,{})
    assert len(first)==1
    assert "Добыча" in job.notification_text(62559,first,NOW,300)
    # Disappears temporarily because it went to sleep; daily once-key retained.
    _,empty=job.new_events({},state)
    job.preserve_routine_state(empty,state,{"pet_fetch"},NOW+timedelta(minutes=1))
    events2,_=job.get_events(job.routine_rows([{**row,"count":3}],NOW),{"pet_fetch"},NOW)
    assert job.new_events(events2,empty)[0]==[]
    assert job.preserve_routine_state({},state,{"pet_fetch"},NOW+timedelta(hours=1))=={}
    assert job.get_events(rows,{"pet_fetch"},NOW,None,NOW+timedelta(hours=1))[0]=={}

@pytest.mark.asyncio
async def test_cached_projection_reused_without_mutating_cache(monkeypatch):
    calculation=AsyncMock(return_value=[timer()])
    monkeypatch.setattr(job,"project",calculation)
    row=record()
    a=await job.project_cached(62559,row["data"],NOW)
    a.append(timer(name="Stone"))
    b=await job.project_cached(62559,row["data"],NOW)
    assert len(b)==1 and calculation.await_count==1
    await job.project_cached(62559,row["data"],NOW+timedelta(seconds=30))
    assert calculation.await_count==2

@pytest.mark.asyncio
async def test_real_bundled_routine_engine():
    snapshot={"id":62559,"farm":{"bumpkin":{"experience":1000,"skills":{}},
        "inventory":{},"dailyRewards":{"chest":{"collectedAt":MS-86400000}},
        "shipments":{"restockedAt":MS-86400000},"stock":{"Sunflower Seed":0},
        "fishing":{"dailyAttempts":{NOW.date().isoformat():3}},
        "island":{"type":"volcano"},"desert":{"digging":{"grid":[],"extraDigs":0}}}}
    rows=await job.project_routine(snapshot,NOW)
    assert {r["routineCategory"] for r in rows}>={"daily","restock","fishing","digging"}
    events,_=job.get_events(rows,{"daily","restock","fishing","digging"},NOW)
    new,state=job.new_events(events,{})
    assert len(new)==4 and all(k.startswith('["routine",') for k in state)
    assert job.new_events(events,state)[0]==[]

def test_weather_transition_and_confirmation_only():
    captured=NOW
    now=NOW+timedelta(seconds=30)
    t=int((NOW+timedelta(seconds=10)).timestamp()*1000)
    snapshot={"farm":{"island":{"type":"volcano"},"weather":{"forecast":[{"name":"greatFreeze","startAt":t,"endAt":t+86400000}]}}}
    assert job.weather_boundary_crossed(snapshot,captured,now)
    assert not job.weather_boundary_crossed(snapshot,now,now+timedelta(seconds=20))
    timer={"group":"crops","name":"Wheat","label":"Пшеница","at":t,"count":1,"confirmOnly":True}
    events,_=job.get_events([timer],{"crops"},captured,now,now)
    assert not events
    confirmed,_=job.get_events([timer],{"crops"},now,now,now)
    assert len(confirmed)==1
    assert "weather" in prefs.CATEGORIES and "weather" not in prefs.DEFAULT_CATEGORIES

@pytest.mark.asyncio
async def test_real_weather_bundles_and_weather_link():
    start=MS-3600000
    f={"island":{"type":"volcano"},"weather":{"forecast":[{"name":"sunshower","startAt":start,"endAt":start+86400000}]},"crops":{"p":{"x":1,"y":1,"crop":{"name":"Wheat","plantedAt":start,"baseDurationMs":8*3600000}}}}
    snap={"farm":f,"updatedAt":"2026-12-28T11:00:00Z"}
    rows=await job.project(snap,NOW)
    assert next(t for t in rows if t["name"]=="Wheat")["at"]==start+4*3600000
    routine=await job.project_routine(snap,NOW)
    events,_=job.get_events(routine,{"weather"},NOW)
    new,state=job.new_events(events,{})
    assert len(new)==1
    assert "Солнечный дождь" in job.notification_text(62559,new,NOW,300)
    assert "https://" not in job.notification_text(62559,new,NOW,300)
    assert job.new_events(events,state)[0]==[]

def test_friendly_copy_for_all_33_categories():
    assert set(job.HEADLINES)==set(prefs.CATEGORIES)
    base={"category":"crops","name":"Pepper","label":"Перец","action":"","count":44,
          "quantity":88.2,"quantityType":"expected","approx":True,"predicted":False}
    rows=[{**base,"category":c,"label":"Тест <&> "+c,"action":"Можно собрать"}
          for c in prefs.CATEGORIES if c!="deliveries"]
    rows.append({**base,"category":"deliveries","label":"Victoria","profit":.0000001,
                 "requirements":"10 Wood"})
    for row in rows:
        rendered=job.notification_text(62559,[row],NOW,300)
        assert len(rendered)<1000 and "объектов" not in rendered and "Данные" not in rendered
        assert "<&>" not in rendered
        assert all(s not in rendered for s in ("codex/farms?id=62559", "проверено", "по таймеру", "с последней проверки", "PRNG", "Время готовности примерное", "Прибыль примерная"))
    harvest=job.notification_text(62559,[base],NOW,300)
    assert "пора за урожаем" in harvest.lower() and "44 грядки" in harvest and "≈ 88,2 шт." in harvest
    assert "меньше 0,000001 FLOWER" in job.notification_text(62559,[rows[-1]],NOW,300)
    forecast=job.notification_text(62559,[{**base,"predicted":True}],NOW,300)
    assert "Загляни на грядки" in forecast and "по таймеру" not in forecast and "с последней проверки" not in forecast
    assert job.notification_plain(62559,[{**base,"predicted":True}],NOW,300) == "🌻 Пора за урожаем!\n\nЗагляни на грядки и собери урожай:\n• Перец: 44 грядки, ≈ 88,2 шт."
    assert job.notification_plain(62559,[{**base,"approx":False,"quantityType":"exact"}],NOW,300) == "🌻 Пора за урожаем!\n\nУрожай поспел! Вот что можно собрать:\n• Перец: 44 грядки, 88,2 шт."
    mixed=job.notification_plain(62559,[{**base,"label":"Перец","approx":False,"quantityType":"exact"},{**base,"label":"Брокколи","predicted":True}],NOW,300)
    assert "Проверь: Брокколи" in mixed and "Проверь: Перец" not in mixed
    banana={**base,"category":"fruit","label":"Банан","name":"Banana","count":1,"quantity":1.7,"predicted":True}
    assert job.notification_plain(62559,[banana],NOW,300) == "🍎 Пора во фруктовый сад!\n\nЗагляни в сад и собери фрукты:\n• Банан: 1 участок, ≈ 1,7 шт."
    salt={**base,"category":"salt","name":"Salt","label":"Соль","count":6,"quantity":102,"quantityType":"exact","predicted":True}
    assert job.notification_plain(62559,[salt],NOW,300)=="🧂 Пора собирать соль!\n\nЗагляни на соляную ферму и пополни запасы:\n• Соль: 6 участков, 102 шт."
    for category in job.CHECK_INTRO:
        sample=job.notification_text(62559,[{**base,"category":category,"predicted":True}],NOW,300).lower()
        assert all(word not in sample for word in ("похоже", "кажется", "возможно"))
    partial=job.notification_text(62559,[{**base,"count":3,"quantity":None}],NOW,300)
    assert "3 грядки" in partial and "шт." not in partial
    assert "пора" in job.notification_text(62559,[{**base,"category":"fruit","label":"Яблоко","action":"Пересадить","quantity":None}],NOW,300).lower()

def test_weather_local_time_and_safe_digest_length():
    base={"category":"weather","label":"Солнечный дождь","action":"Начнётся в ближайшие 2 часа",
          "detail":"Скорость роста грядок ×2 · до 01-01 02:00 UTC","count":1,
          "quantity":None,"quantityType":None,"approx":False,"predicted":False}
    now=datetime(2026,12,31,23,0,tzinfo=timezone.utc)
    text=job.notification_text(62559,[base],now,300)
    assert "скоро начнётся" in text and "01.01, 07:00" in text
    assert "UTC" not in text and "https://" not in text
    crops=[{**base,"category":"crops","label":str(i)+"<>&"*30,"action":"","count":11,
            "quantity":123,"quantityType":"exact"} for i in range(120)]
    text=job.notification_text(62559,crops,NOW,300)
    assert len(text)<=3500 and text.count("<b>")==text.count("</b>")
    assert text.count("<a href=")==text.count("</a>") and "И ещё несколько дел" in text
    assert "codex/farms?id=62559" not in text and "проверено" not in text
    assert len(job.notification_plain(62559,crops,NOW,300))<4096

@pytest.mark.asyncio
async def test_notification_plain_fallback_has_no_buttons(monkeypatch):
    from aiogram.methods import SendMessage
    conn=MagicMock(fetchval=AsyncMock(return_value=1),execute=AsyncMock())
    bad_request=job.TelegramBadRequest(method=SendMessage(chat_id=1,text="x"),message="Rejected")
    bot=MagicMock(send_message=AsyncMock(side_effect=[bad_request,None]))
    monkeypatch.setattr(job,"project",AsyncMock(return_value=[timer()]))
    await job.handle_row(conn,bot,record(),NOW,2)
    assert bot.send_message.await_count==2
    for sent in bot.send_message.await_args_list:
        assert sent.kwargs.get("reply_markup") is None
        assert "https://" not in sent.args[1] and "проверено" not in sent.args[1]
    assert bot.send_message.await_args.kwargs["parse_mode"] is None

def test_pet_petting_digest_summarizes_new_pets_without_names():
    timers=[timer(group="animals",name=name,label=name,facility="Pet House",
                   action="Погладить питомца",count=1,quantity=None,quantityType=None,
                   approx=False,at=MS+1000) for name in ("Barkley","Mudhorn","Peanuts","Pippin","Roan")]
    events,_=job.get_events(timers,{"pets"},NOW,forecast_at=NOW+timedelta(seconds=2))
    new,state=job.new_events(events,{})
    assert len(state)==5
    assert job.notification_plain(62559,new,NOW,300)=="🐾 Питомцы ждут ласки!\n\nПора погладить 5 питомцев."
    assert job.new_events(events,state)[0]==[]
    timers[0]["at"]=MS-1000
    events,_=job.get_events(timers,{"pets"},NOW,forecast_at=NOW+timedelta(seconds=2))
    new,_=job.new_events(events,{})
    text=job.notification_plain(62559,new,NOW,300)
    assert "Пора погладить 1 питомца." in text and "Проверь ещё 4 питомцев." in text
    assert all(t["name"] not in text for t in timers)
    # Different actions remain visible, rather than disappearing into petting.
    other={**new[0],"action":"Нужно лечение","label":"A","count":1}
    text=job.notification_plain(62559,[*new,other],NOW,300)
    assert "Нужно вылечить" in text and "Пора погладить 1 питомца." in text

@pytest.mark.asyncio
async def test_adjacent_harvests_coalesce_without_future_or_duplicate_alerts(monkeypatch):
    conn=MagicMock(fetchval=AsyncMock(return_value=1),execute=AsyncMock())
    bot=MagicMock(send_message=AsyncMock())
    due=NOW+timedelta(seconds=45)
    timers=[timer(name="Broccoli",label="Брокколи",at=int(due.timestamp()*1000),count=43,quantity=86,quantityType="expected"),
            timer(name="Broccoli",label="Брокколи",at=int(due.timestamp()*1000)+7000,count=23,quantity=46,quantityType="expected")]
    monkeypatch.setattr(job,"project",AsyncMock(return_value=timers))
    row=record(fast_mode=True,categories=["crops"])
    await job.handle_row(conn,bot,row,due,1)
    bot.send_message.assert_not_awaited()
    state=conn.fetchval.await_args.args[3]
    assert state=={}
    row=record(fast_mode=True,categories=["crops"],last_snapshot_at=NOW,notified=state)
    await job.handle_row(conn,bot,row,due+timedelta(seconds=15),1)
    bot.send_message.assert_awaited_once()
    assert "66 грядок, ≈ 132 шт." in bot.send_message.await_args.args[1]
    state=conn.fetchval.await_args.args[3]
    assert len(state)==2
    row=record(fast_mode=True,categories=["crops"],last_snapshot_at=NOW,notified=state)
    await job.handle_row(conn,bot,row,due+timedelta(seconds=30),1)
    assert bot.send_message.await_count==1

def test_coalescing_is_bounded_and_only_matching_groups():
    timers=[timer(at=MS-1000,count=3),
            timer(at=MS+20000,count=2),
            timer(at=MS+80000,count=1),
            timer(group="mining",name="Wood",label="Дерево",at=MS-1000)]
    events,_=job.get_events(timers,{"crops","mining"},NOW)
    delayed=job.defer_close_collections(timers,events,{},{"crops","mining"},NOW)
    assert len(delayed)==1 and events[next(iter(delayed))]["category"]=="crops"
    later=NOW+timedelta(seconds=25)
    events,_=job.get_events(timers,{"crops","mining"},NOW,forecast_at=later)
    assert not job.defer_close_collections(timers,events,{},{"crops","mining"},later)
    # A future row that requires a real snapshot must never delay confirmed rows.
    timers[1]["confirmOnly"]=True
    events,_=job.get_events(timers,{"crops","mining"},NOW)
    assert not job.defer_close_collections(timers,events,{},{"crops","mining"},NOW)

@pytest.mark.asyncio
async def test_pete_quest_uses_actual_snapshot_not_forecast_and_enriches(monkeypatch):
    quest={"id":62559,"updatedAt":NOW.isoformat(),"farm":{"telegram":{"quest":{"name":"golden-fish","startAt":MS+1000}}}}
    due=NOW+timedelta(seconds=2)
    projected=await job.project(quest,NOW)
    timers=[r for r in projected if r.get("facility")=="Telegram"]
    assert len(timers)==1 and timers[0]["at"]==MS+1000
    assert job.get_events(timers,{"deliveries"},due)[0]=={}
    assert job.get_events(timers,{"telegram_quest"},NOW,forecast_at=due)[0]=={}
    assert "telegram_quest" not in prefs.DEFAULT_CATEGORIES
    conn=MagicMock(fetchval=AsyncMock(return_value=1),execute=AsyncMock())
    bot=MagicMock(send_message=AsyncMock())
    monkeypatch.setattr(job,"fetch_pete_prices",AsyncMock(return_value={"Coins":.001,"Gem":.1}))
    row=record(fast_mode=True,categories=["telegram_quest"],captured_at=due,data=quest)
    await job.handle_row(conn,bot,row,due,1)
    bot.send_message.assert_awaited_once()
    text=bot.send_message.await_args.args[1]
    assert "Новое задание от Пампкин Пита" in text and "Golden Fish" in text
    assert "🏆 Лучший выбор: Поймать рыбу" in text and "15 гемов" in text and "50 монет" in text
    state=conn.fetchval.await_args.args[3]
    assert len(state)==1
    row=record(fast_mode=True,categories=["telegram_quest"],captured_at=due+timedelta(seconds=10),last_snapshot_at=due,data=quest,notified=state)
    await job.handle_row(conn,bot,row,due+timedelta(seconds=10),1)
    assert bot.send_message.await_count==1 and job.fetch_pete_prices.await_count==1
    # Completing a quest moves startAt to the next day; no second notification today.
    next_quest={"id":62559,"updatedAt":NOW.isoformat(),"farm":{"telegram":{"quest":{"name":"chicken-race","startAt":MS+86400000}}}}
    row=record(fast_mode=True,categories=["telegram_quest"],captured_at=due+timedelta(seconds=20),last_snapshot_at=due,data=next_quest,notified=state)
    await job.handle_row(conn,bot,row,due+timedelta(seconds=20),1)
    assert bot.send_message.await_count==1 and job.fetch_pete_prices.await_count==1

def test_pete_catalogue_and_best_reward_without_fabricated_values():
    from shared import pete_quests as p
    assert len(p.QUESTS)==45
    assert p.find_quest("ghostly_harvest")[0]=="Ghostly Harvest"
    assert p.find_quest("Bert’s Portal")[0]=="Bert's Portal"
    assert p.find_quest("unknown") is None
    assert p.best_options(p.QUESTS["Golden Fish"],{"Coins":.001,"Gem":.1})=={0}
    assert p.best_options(p.QUESTS["Golden Fish"],{"Coins":.001})==set()
    assert p.best_options(p.QUESTS["Wishing Well"],{})=={0}
    assert p.best_options(p.QUESTS["Bard's Visit"],{"Coins":.001})=={0}
    assert "Сравнить все награды" in p.describe("Golden Fish",{"Coins":.001})
    assert "🏆" not in p.describe("Golden Fish",{"Coins":.001})
    assert p.option_value({"Gem":5}, {}) is None
    assert all(k in p.LABELS for rewards in p.QUESTS.values() for _,r in rewards for k in r)

@pytest.mark.asyncio
async def test_real_bundled_smart_advice_uses_weekly_dedup():
    from datetime import datetime, timezone
    now=datetime(2026,12,30,12,tzinfo=timezone.utc)
    ms=int(now.timestamp()*1000)
    week=int(datetime(2026,12,28,tzinfo=timezone.utc).timestamp()*1000)
    farm={"inventory":{"Doll":1},"bounties":{"requests":[{"id":"d1","name":"Pig Doll"},{"id":"d2","name":"Pig Doll"},{"id":"cow","name":"Cow","level":2,"items":{"Duende Cap":6}},{"id":"coins","name":"Cow","level":15,"coins":1000},{"id":"sheep","name":"Sheep","level":2,"items":{"Duende Cap":6}}],"completed":[]},
          "craftingBox":{"queue":[{"id":"queue","type":"collectible","name":"Pig Doll","readyAt":ms+3600000}],"recipes":{}},
          "buildings":{"Crafting Box":[{"coordinates":{"x":1,"y":1},"readyAt":week}]},
          "barn":{"animals":{"cow":{"type":"Cow","state":"idle","experience":180,"claimedExperience":180,"awakeAt":0},"sheep":{"type":"Sheep","state":"idle","experience":7200,"claimedExperience":7200,"awakeAt":0}}}}
    snap={"id":62559,"farm":farm}
    rows=await job.project_routine(snap,now)
    events,_=job.get_events(rows,{"smart"},now)
    new,state=job.new_events(events,{})
    text=job.notification_text(62559,new,now,300)
    assert "Доска Поппи" in text and "Pig Doll ×1 уже в крафте" in text
    assert "Корова" in text and "180 XP" in text and "Овца" not in text and "ур. 15" not in text
    assert "smart" not in prefs.DEFAULT_CATEGORIES
    assert "Пампкин Пит" not in text
    assert job.new_events(events,state)[0]==[]
    # A weekly advice state is not repeated on a new snapshot with only progress changing.
    after=now+timedelta(minutes=1)
    job.preserve_routine_state({},state,{"smart"},after)
    assert job.new_events(events,state)[0]==[]

@pytest.mark.asyncio
async def test_real_wood_wave_including_instant_repeat():
    farm={"inventory":{"Axe":"58"}, "farmActivity":{"Basic Tree Chopped":29744,"Ancient Tree Chopped":12887},
          "bumpkin":{"skills":{"Tough Tree":3,"Lumberjack's Extra":1,"Tree Turnaround":1,"Tree Charge":1}},
          "collectibles":{"Squirrel":[{"coordinates":{"x":0,"y":0},"readyAt":0}]},
          "trees":{str(i):{"x":i,"y":0,**({"tier":2,"multiplier":4,"name":"Ancient Tree"} if i<6 else {}),
                          "wood":{"choppedAt":MS-7200000,"baseDurationMs":3600000}} for i in range(8)}}
    rows=await job.project({"nft_id":"62559","farm":farm},NOW)
    events,_=job.get_events(rows,{"mining"},NOW)
    new,state=job.new_events(events,{})
    assert sum(r["count"] for r in new)==8
    assert sum(r["quantity"] for r in new)==pytest.approx(60.4)
    msg=job.notification_text(62559,new,NOW,300)
    assert "8 деревьев, ≈ 60,4 шт." in msg
    assert job.new_events(events,state)[0]==[]

@pytest.mark.asyncio
async def test_midnight_pigs_and_cows_both_notify_without_quiet_hours(monkeypatch):
    # Reproduce the two readiness times reported by the pilot owner, with
    # one fresh snapshot covering both and a restarted worker.
    captured=datetime(2026,12,28,19,5,0,tzinfo=timezone.utc)
    first=captured+timedelta(minutes=1)
    second=first+timedelta(minutes=1)
    rows=[timer(group="animals",name="Pig",label="Свиньи",facility="pigpen",
                action="Проснутся / нужны корм и опыт",at=int(first.timestamp()*1000),count=6,quantity=None),
          timer(group="animals",name="Cow",label="Коровы",facility="barn",
                action="Проснутся / нужны корм и опыт",at=int(second.timestamp()*1000),count=5,quantity=None)]
    conn=MagicMock(fetchval=AsyncMock(return_value=1),execute=AsyncMock())
    bot=MagicMock(send_message=AsyncMock())
    monkeypatch.setattr(job,"project",AsyncMock(return_value=rows))
    row=record(categories=["animals"],fast_mode=True,captured_at=captured)
    await job.handle_row(conn,bot,row,first,1)
    assert "Свиньи" in bot.send_message.await_args.args[1] and "Коровы" not in bot.send_message.await_args.args[1]
    assert "6 свиней" in bot.send_message.await_args.args[1]
    state=conn.fetchval.await_args.args[3]
    await job.handle_row(conn,bot,record(**{**row,"notified":state,"last_snapshot_at":captured}),second,1)
    assert "Коровы" in bot.send_message.await_args.args[1]
    assert "5 животных" in bot.send_message.await_args.args[1]
    assert bot.send_message.await_count==2

@pytest.mark.asyncio
async def test_long_digest_never_reserves_omitted_rows_and_retries_rejected_batch(monkeypatch):
    from aiogram.methods import SendMessage
    # Use many distinct labels to force several Telegram messages, including
    # an animal row late in category order. Reject only the second message.
    rows=[timer(name="crop"+str(i),label="Культура "+str(i)+"<>&"*20,count=1)
          for i in range(65)]
    rows.append(timer(group="animals",name="Pig",label="Свиньи",facility="pigpen",count=6))
    monkeypatch.setattr(job,"project",AsyncMock(return_value=rows))
    conn=MagicMock(fetchval=AsyncMock(return_value=1),execute=AsyncMock())
    bad=job.TelegramBadRequest(method=SendMessage(chat_id=1,text="x"),message="Rejected")
    bot=MagicMock(send_message=AsyncMock(side_effect=[None,bad,bad]))
    row=record(categories=["crops","animals"],fast_mode=False)
    await job.handle_row(conn,bot,row,NOW,1)
    # First batch reserved and delivered; second HTML/plain rejected, so only
    # the first survives. Strict mode must still process the same snapshot.
    reservations=[c.args for c in conn.fetchval.await_args_list if "SET notified" in c.args[0]]
    first_state=reservations[0][3]
    assert 0<len(first_state)<len(rows)
    assert reservations[-1][3]==first_state and reservations[-1][4] is None
    assert all(not c.args[1].endswith(job.TRUNCATION_NOTICE) for c in bot.send_message.await_args_list)
    bot.send_message=AsyncMock()
    row=record(categories=["crops","animals"],fast_mode=False,notified=first_state)
    await job.handle_row(conn,bot,row,NOW+timedelta(seconds=61),1)
    interim=conn.fetchval.await_args.args
    assert len(interim[3])<len(rows) and interim[4] is None
    row=record(categories=["crops","animals"],fast_mode=False,notified=interim[3])
    await job.handle_row(conn,bot,row,NOW+timedelta(seconds=80),1)
    assert len(conn.fetchval.await_args.args[3])==len(rows)
    assert any("Свиньи" in c.args[1] for c in bot.send_message.await_args_list)
    assert all(not c.args[1].endswith(job.TRUNCATION_NOTICE) for c in bot.send_message.await_args_list)

def test_diagnostics_reports_current_quiet_without_exposing_state():
    now=datetime(2026,12,28,19,7,tzinfo=timezone.utc)
    row=record(quiet_start=0,quiet_end=480,last_delivery_status="sent",
               last_delivery_categories=["animals","invalid"],last_delivery_at=now-timedelta(minutes=10),notified={"PRIVATE":1})
    d=prefs.notification_diagnostics(row,now)
    assert d["mode"]=="quiet" and d["quietUntil"]=="2026-12-29T03:00:00+00:00"
    assert d["lastDeliveryAt"]=="2026-12-28T18:57:00+00:00" and d["lastDeliveryCategories"]==["animals"]
    assert "PRIVATE" not in str(d)

def test_quiet_preview_cross_midnight_and_selected_window():
    # 23:30 local, quiet 00:00–08:00, upcoming UTC timestamps straddle local midnight.
    now=datetime(2026,12,28,18,30,tzinfo=timezone.utc)
    row=record(quiet_start=0,quiet_end=480,utc_offset=300,categories=["mining","animals","crops"])
    start,end=job.pending_quiet_preview(row,now)
    assert start==datetime(2026,12,28,19,0,tzinfo=timezone.utc)
    assert end==datetime(2026,12,29,3,0,tzinfo=timezone.utc)
    def ts(minutes):return int((start+timedelta(minutes=minutes)).timestamp()*1000)
    timers=[timer(group="mining",name="Wood",label="Древесина",count=4,at=ts(10)),
            timer(group="mining",name="Wood",label="Древесина",count=4,at=ts(11)),
            timer(group="animals",name="Cow",label="Коровы",facility="barn",count=5,action="Проснутся / нужны корм и опыт",at=ts(25)),
            timer(group="crops",name="Wheat",label="Пшеница",at=ts(60),count=1),
            timer(group="crops",name="Early",label="До тишины",at=ts(-1)),
            timer(group="crops",name="Late",label="После первого часа",at=ts(61)),
            timer(group="crops",name="Blocked",label="Не подтверждено",at=ts(15),confirmOnly=True),
            timer(group="fruit",name="Banana",label="Отключено",at=ts(15))]
    upcoming=job.quiet_preview_rows(timers,set(row["categories"]),start,end)
    assert [(r["name"],r["count"]) for r in upcoming]==[("Wood",8),("Cow",5),("Wheat",1)]
    msg=job.quiet_preview_text(upcoming,start,now,300)
    assert "8 деревьев в 00:10–00:11 (через 40–41 мин)" in msg
    assert "Коровы" in msg and "00:25" in msg and "01:00" in msg
    assert all(x not in msg for x in ("До тишины","После первого часа","Не подтверждено","Отключено"))
    assert not job.pending_quiet_preview({**row,"quiet_preview_at":start},now)
    assert not job.pending_quiet_preview(row,start)
    assert job.quiet_preview_check(row,now-timedelta(minutes=1),now+timedelta(minutes=4))==now
    # Short quiet duration excludes resources that mature after silence ends.
    short=prefs.next_quiet_window(now,300,0,20)
    assert short and [r["name"] for r in job.quiet_preview_rows(timers,set(row["categories"]),*short)]==["Wood"]
    assert prefs.next_quiet_window(now,300,None,None) is None

@pytest.mark.asyncio
async def test_quiet_preview_even_strict_mode_once_and_normal_state_untouched(monkeypatch):
    captured=datetime(2026,12,28,18,30,tzinfo=timezone.utc)
    start=captured+timedelta(minutes=30)
    at=int((start+timedelta(minutes=10)).timestamp()*1000)
    rows=[timer(group="mining",name="Wood",label="Древесина",count=8,at=at)]
    monkeypatch.setattr(job,"project",AsyncMock(return_value=rows))
    conn=MagicMock(fetchval=AsyncMock(return_value=1),execute=AsyncMock())
    bot=MagicMock(send_message=AsyncMock())
    old={"previous":4}
    row=record(categories=["mining"],quiet_start=0,quiet_end=480,fast_mode=False,
               captured_at=captured,last_snapshot_at=captured,notified=old)
    await job.handle_row(conn,bot,row,captured,1)
    bot.send_message.assert_awaited_once()
    assert "Скоро тихие часы!" in bot.send_message.await_args.args[1]
    assert "00:10" in bot.send_message.await_args.args[1]
    reservations=[c.args for c in conn.fetchval.await_args_list if "quiet_preview_at" in c.args[0]]
    assert len(reservations)==1 and reservations[0][3]==start
    assert not any("SET notified" in c.args[0] for c in conn.fetchval.await_args_list)
    await job.handle_row(conn,bot,{**row,"quiet_preview_at":start},captured+timedelta(seconds=30),1)
    assert bot.send_message.await_count==1
    # Starting quiet hours never sends a preview (even if it was missed).
    await job.handle_row(conn,bot,row,start,1)
    assert bot.send_message.await_count==1
    assert old=={"previous":4}

@pytest.mark.asyncio
async def test_quiet_preview_refuses_stale_and_retries_definite_rejection(monkeypatch):
    from aiogram.methods import SendMessage
    now=datetime(2026,12,28,18,30,tzinfo=timezone.utc)
    start=now+timedelta(minutes=30)
    conn=MagicMock(fetchval=AsyncMock(return_value=1),execute=AsyncMock())
    bot=MagicMock(send_message=AsyncMock())
    stale=record(categories=["mining"],quiet_start=0,quiet_end=480,fast_mode=True,captured_at=now-timedelta(minutes=6))
    monkeypatch.setattr(job,"project",AsyncMock(side_effect=AssertionError("stale preview")))
    await job.handle_row(conn,bot,stale,now,1)
    bot.send_message.assert_not_awaited()
    row=record(categories=["mining"],quiet_start=0,quiet_end=480,fast_mode=True,captured_at=now)
    rows=[timer(group="mining",name="Wood",label="Древесина",count=8,at=int((start+timedelta(minutes=10)).timestamp()*1000))]
    monkeypatch.setattr(job,"project",AsyncMock(return_value=rows))
    bad=job.TelegramBadRequest(method=SendMessage(chat_id=1,text="x"),message="Rejected")
    bot.send_message=AsyncMock(side_effect=bad)
    await job.handle_row(conn,bot,row,now,1)
    bot.send_message.assert_awaited_once()
    assert any("SET quiet_preview_at=$3" in c.args[0] and c.args[3] is None for c in conn.execute.await_args_list)


def test_social_reminder_local_time_quiet_and_dedup():
    # 20:00 local UTC+5, not 20:00 UTC.
    now=NOW+timedelta(hours=3)
    row=record(social_reminder_minute=1200,categories=[],captured_at=None,data=None)
    assert job.social_reminder_due(row,now)==now.date()
    assert job.social_reminder_due(row,now-timedelta(seconds=1)) is None
    assert job.social_reminder_due(row,now+timedelta(minutes=30)) is None
    assert job.social_reminder_due({**row,"enabled":False},now) is None
    assert job.social_reminder_due({**row,"quiet_start":1140,"quiet_end":480},now) is None
    assert job.social_reminder_due({**row,"social_reminder_sent_day":now.date()},now) is None
    assert job.social_reminder_due({**row,"social_reminder_retry_at":now+timedelta(minutes=1)},now) is None
    assert job.social_reminder_due({**row,"social_reminder_sent_day":now.date()},now+timedelta(days=1)) is not None


@pytest.mark.asyncio
async def test_social_reminder_does_not_read_snapshot_or_queue():
    now=NOW+timedelta(hours=3)
    row=record(social_reminder_minute=1200,categories=[],captured_at=None,data=None)
    conn=AsyncMock()
    conn.fetchval.return_value=1
    bot=AsyncMock()
    await job.send_social_reminder(conn,bot,row,now)
    bot.send_message.assert_awaited_once()
    assert "Если сегодня ещё не помогал" in bot.send_message.await_args.args[1]
    assert "social_reminder_sent_day" in conn.fetchval.await_args.args[0]
    conn.execute.assert_not_awaited()
    conn.fetchval.return_value=None
    await job.send_social_reminder(conn,bot,row,now)
    bot.send_message.assert_awaited_once()


@pytest.mark.asyncio
async def test_social_reminder_pilot_gate(monkeypatch):
    monkeypatch.setattr(job.config,"FARM_FEATURE_PUBLIC",False)
    monkeypatch.setattr(job.config,"ADMIN_TELEGRAM_IDS",[1])
    row=record(social_reminder_minute=1200,farm_id=999)
    conn=AsyncMock();bot=AsyncMock()
    await job.send_social_reminder(conn,bot,row,NOW+timedelta(hours=3))
    conn.fetchval.assert_not_awaited()
    bot.send_message.assert_not_awaited()


@pytest.mark.asyncio
async def test_social_reminder_real_postgres_selection_and_reservation():
    import os
    import asyncpg
    from pathlib import Path

    dsn=os.getenv("SOCIAL_REMINDER_TEST_DSN")
    if not dsn:
        pytest.skip("isolated PostgreSQL service only")
    conn=await asyncpg.connect(dsn)
    try:
        # Temporary tables only; never modify a persistent test or production table.
        await conn.execute("""
            CREATE TEMP TABLE farmers(telegram_id bigint PRIMARY KEY,farm_id bigint);
            CREATE TEMP TABLE goblin_farm_notifications(
                telegram_id bigint PRIMARY KEY,revision int DEFAULT 0,enabled boolean,
                utc_offset int,quiet_start int,quiet_end int
            );
        """)
        migration=Path(__file__).parent.parent/"migrations"/"019_social_reminder.sql"
        await conn.execute(migration.read_text())
        now=datetime.now(timezone.utc)
        minute=now.hour*60+now.minute
        await conn.execute("INSERT INTO farmers VALUES (1,62559),(2,123),(3,124),(4,125)")
        await conn.execute("""
            INSERT INTO goblin_farm_notifications
            (telegram_id,enabled,utc_offset,quiet_start,quiet_end,social_reminder_minute)
            VALUES (1,true,0,NULL,NULL,$1),(2,true,0,$1,($1+60)%1440,$1),
                   (3,false,0,NULL,NULL,$1),(4,true,0,NULL,NULL,NULL)
        """,minute)
        bot=AsyncMock()
        await job.run_social_reminders(conn,bot,now)
        bot.send_message.assert_awaited_once()
        assert bot.send_message.await_args.args[0]==1
        assert await conn.fetchval("SELECT social_reminder_sent_day FROM goblin_farm_notifications WHERE telegram_id=1")==now.date()
        await job.run_social_reminders(conn,bot,now)
        bot.send_message.assert_awaited_once()
    finally:
        await conn.close()


def test_love_island_reminder_describes_games_not_claimable_rewards():
    island=[timer(group="production",name="Love Charm",facility="Love Island",label=label,
                  action="Дневная награда",at=0,count=1,quantity=None,quantityType=None,approx=False)
            for label in ("Love Marvel","Lover's Push")]
    events,_=job.get_events(island,{"other"},NOW)
    rows,_=job.new_events(events,{})
    message=job.notification_plain(62559,rows,NOW,300)
    assert "Остров любви открыт" in message and "сыграть в мини-игры" in message
    assert "Кракен любви" in message and "Порыв влюблённых" in message
    assert "Можно забрать награду" not in message
    bud=timer(group="production",name="Bud Box",facility="Bud Box",label="Bud Box · Port",
              action="Открыть сундук",at=0,count=1,quantity=None,quantityType=None,approx=False)
    events,_=job.get_events([*island,bud],{"other"},NOW)
    rows,_=job.new_events(events,{})
    mixed=job.notification_text(62559,rows,NOW,300)
    assert "Остров любви: Кракен любви — можно сыграть" in mixed
    assert "Bud Box · Port: Можно открыть сундук" in mixed
    assert "Можно забрать награду" not in mixed
    events,_=job.get_events([*island,timer()],{"other","crops"},NOW)
    rows,_=job.new_events(events,{})
    digest=job.notification_plain(62559,rows,NOW,300)
    assert "Кракен любви — можно сыграть" in digest and "Пшеница" in digest


@pytest.mark.asyncio
async def test_mixed_morning_notifications_separated_and_reserved_once(monkeypatch):
    # Reproduce the user's mixed feed: quest + daily reminders + Poppy + animals.
    raw=[
        ("restock","supply","Бесплатная поставка","Пополнить",1,""),
        ("bounties","bounty","Баунти","Сдать",1,"Lumber Doll · оцени расходы отдельно"),
        ("fishing","fish","Рыбалка","Порыбачить",55,""),
        ("digging","dig","Раскопки","Копать",31,""),
        ("smart","poppy","Доска Поппи","План закрытия",12,"Осталось 12/27. Нужно Sizzle Doll ×1, проверь рецепт. Нужно Ember Doll ×1. Бонус: 100 тикетов."),
        ("smart","cow","Корова","Дождаться пробуждения",1,"Животное ур. 14 подходит для баунти ур. 11. До пробуждения около 15 ч; забери продукцию перед сдачей."),
    ]
    routine=job.routine_rows([{"category":cat,"key":key,"label":label,"action":action,"count":count,"detail":detail,"at":MS-1000,"validUntil":MS+3600000} for cat,key,label,action,count,detail in raw],NOW)
    quest=timer(group="deliveries",name="Telegram",label="Задание Telegram",facility="Telegram",action="Ежедневное задание",at=MS-1000,approx=False,count=1,quantity=None)
    monkeypatch.setattr(job,"project",AsyncMock(return_value=[quest]))
    monkeypatch.setattr(job,"project_routine",AsyncMock(return_value=routine))
    monkeypatch.setattr(job,"fetch_pete_prices",AsyncMock(return_value={"Coins":.000821}))
    snapshot={"id":62559,"updatedAt":NOW.isoformat(),"farm":{"telegram":{"quest":{"name":"whispering-flowers","startAt":MS-1000}}}}
    categories=["telegram_quest","restock","bounties","fishing","digging","smart"]
    conn=MagicMock(fetchval=AsyncMock(return_value=1),execute=AsyncMock())
    bot=MagicMock(send_message=AsyncMock())
    row=record(categories=categories,data=snapshot,fast_mode=True)
    await job.handle_row(conn,bot,row,NOW,1)
    assert bot.send_message.await_count==3
    quest_msg,daily,smart=[c.args[1] for c in bot.send_message.await_args_list]
    assert "Новое задание от Пампкин Пита" in quest_msg and "Whispering Flowers" in quest_msg
    assert "Доска Поппи" not in quest_msg and "Рыбалка" not in quest_msg
    assert "Ежедневные дела" in daily and "55 попыток" in daily and "31 попытка" in daily and "Lumber Doll" in daily
    assert "Пампкин Пит" not in daily and "Умные подсказки" not in daily
    assert "Умные подсказки" in smart and "Доска Поппи" in smart and "Коровы за билеты" in smart
    assert "Курица" not in smart
    assert "Корова: ур. 14 (нужен 11)" in smart and smart.count("Забери продукцию перед сдачей.")==1
    assert all(not m.endswith(job.TRUNCATION_NOTICE) for m in (quest_msg,daily,smart))
    reservations=[c.args for c in conn.fetchval.await_args_list if "SET notified" in c.args[0]]
    assert [len(r[3]) for r in reservations]==[1,5,7]
    assert reservations[-1][4]==NOW and reservations[0][4] is None
    await job.handle_row(conn,bot,record(**{**row,"notified":reservations[-1][3],"last_snapshot_at":NOW}),NOW+timedelta(seconds=15),1)
    assert bot.send_message.await_count==3


@pytest.mark.asyncio
async def test_confirmed_sickness_is_urgent_and_cure_then_new_pig_not_lost(monkeypatch):
    base={"id":62559,"updatedAt":NOW.isoformat(),"farm":{"pigpen":{"animals":{
        "one":{"type":"Pig","state":"sick","awakeAt":MS+3600000},
        "two":{"type":"Pig","state":"idle","awakeAt":MS+3600000,"healthCheckedAt":MS-1000},
    }},"barn":{"animals":{"cow":{"type":"Cow","state":"idle","healthCheckedAt":MS-999999}}}}}
    timers=await job.project(base,NOW)
    sick=[r for r in timers if r["action"]=="Нужно лечение"]
    assert len(sick)==1 and sick[0]["facility"]=="pigpen" and sick[0]["at"]==0 and sick[0]["confirmOnly"]
    events,_=job.get_events(timers,{"animals"},NOW)
    new,state=job.new_events(events,{})
    assert len(new)==1
    message=job.notification_plain(62559,new,NOW,300)
    assert "Животным нужна помощь" in message and "1 свинья" in message and "Barn Delight" in message
    assert job.new_events(events,state)[0]==[]
    # A different pig falls ill while the first is healed: count unchanged,
    # but the identity is distinct, so the new case must be announced.
    base["farm"]["pigpen"]["animals"]["one"]["state"]="idle"
    base["farm"]["pigpen"]["animals"]["two"]["state"]="sick"
    timers=await job.project(base,NOW+timedelta(seconds=30))
    later,_=job.get_events(timers,{"animals"},NOW+timedelta(seconds=30))
    new2,state2=job.new_events(later,state)
    assert len(new2)==1 and new2[0]["eventKey"]!=new[0]["eventKey"]
    crop_events,_=job.get_events([timer()],{"crops"},NOW)
    crop,_=job.new_events(crop_events,{})
    batches=list(job.notification_batches(62559,[*crop,*new2],NOW,300))
    assert len(batches)==2 and all(r["action"]=="Нужно лечение" for r in batches[0])
    base["farm"]["pigpen"]["animals"]["two"]["state"]="idle"
    healthy=await job.project(base,NOW+timedelta(minutes=1))
    assert not any(r["action"]=="Нужно лечение" for r in healthy)
    assert job.get_events(healthy,{"animals"},NOW+timedelta(minutes=1))[0]=={}


@pytest.mark.asyncio
async def test_shrine_expiry_uses_actual_snapshot_renewal_extension_and_golden(monkeypatch):
    day=86400000
    due=NOW+timedelta(seconds=30)
    expire=int(due.timestamp()*1000)
    def p(start,**kw):return {"createdAt":start,"coordinates":{"x":0,"y":0},**kw}
    farm={"collectibles":{
        "Moth Shrine":[p(expire-7*day)],
        "Sparrow Shrine":[p(MS-7*day,extendedMs=day)],
        "Badger Shrine":[p(MS-7*day,removedAt=MS-1000)],
        "Collie Shrine":[p(MS-12*day)],
        "Bear Shrine":[p(MS-7*day,coordinates=None)],
        "Legendary Shrine":[p(MS-day-1000)],
        "Obsidian Shrine":[p(MS-14*day-1000)],
        "Trading Shrine":[p(MS-30*day-1000)],
    }}
    snap={"id":62559,"updatedAt":NOW.isoformat(),"farm":farm}
    rows=job.shrine_expiry_rows(snap,NOW)
    result={r['name']:r['at'] for r in rows}
    assert result=={"Moth Shrine":expire,"Sparrow Shrine":MS+day,"Legendary Shrine":MS-1000,"Obsidian Shrine":MS-1000,"Trading Shrine":MS-1000}
    assert "shrines" not in prefs.DEFAULT_CATEGORIES
    events,_=job.get_events(rows,{"shrines"},NOW,forecast_at=due)
    assert "Moth Shrine" not in [r["name"] for r in events.values()]
    due_rows=job.shrine_expiry_rows(snap,due)
    events,_=job.get_events(due_rows,{"shrines"},due)
    new,state=job.new_events(events,{})
    assert "Moth Shrine" in [r["name"] for r in new]
    assert "Пора продлить святыни" in job.notification_plain(62559,new,due,300)
    assert "Moth Shrine: бонус закончился" in job.notification_plain(62559,new,due,300)
    assert job.new_events(events,state)[0]==[]
    # A new actual placement/renewal cannot produce a stale expiry notice.
    farm["collectibles"]["Moth Shrine"][0]["createdAt"]=expire
    renewed=job.shrine_expiry_rows(snap,due)
    assert next(r for r in renewed if r["name"]=="Moth Shrine")["at"]==expire+7*day
    farm["collectibles"]["Golden Shrine"]=[p(MS-day,placedAt=MS-1000)]
    assert {r["name"] for r in job.shrine_expiry_rows(snap,due)}=={"Legendary Shrine","Trading Shrine"}
    farm["collectibles"].pop("Golden Shrine")
    # Preserve the priority in mixed notifications and don't use the forecast.
    crop_events,_=job.get_events([timer()],{"crops"},due)
    crop,_=job.new_events(crop_events,{})
    batches=list(job.notification_batches(62559,[*crop,*new],due,300))
    assert len(batches)==2 and all(r["category"]=="shrines" for r in batches[0])
    assert not job.get_events(due_rows,{"shrines"},due,wall_at=due+timedelta(days=1))[0]

@pytest.mark.asyncio
async def test_shrine_engine_reads_confirmed_actual_expiry(monkeypatch):
    farm={"collectibles":{"Moth Shrine":[{"coordinates":{"x":1,"y":1},"createdAt":MS-7*86400000-1000}]}}
    snap={"id":62559,"updatedAt":NOW.isoformat(),"farm":farm}
    row=record(categories=["shrines"],data=snap,fast_mode=True)
    conn=MagicMock(fetchval=AsyncMock(return_value=1),execute=AsyncMock())
    bot=MagicMock(send_message=AsyncMock())
    await job.handle_row(conn,bot,row,NOW,1)
    bot.send_message.assert_awaited_once()
    assert "Moth Shrine: бонус закончился" in bot.send_message.await_args.args[1]
