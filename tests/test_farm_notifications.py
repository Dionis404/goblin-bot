from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock

import pytest

from bot import farm_notifications as ui
from jobs import farm_notifications as job
from shared import farm_notifications as prefs

@pytest.fixture(autouse=True)
def public_mode_for_existing_tests(monkeypatch):
    monkeypatch.setattr(job.config,"FARM_FEATURE_PUBLIC",True)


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
    assert "20" in text
    assert sum((button.callback_data or "").startswith("farm_notify:cat:")
               for row in keyboard.inline_keyboard for button in row)==20
    events,_=job.get_events([timer(label="<Wheat>")],{"crops"},NOW)
    new,_=job.new_events(events,{})
    text=job.notification_text(62559,new,NOW,300)
    assert "&lt;Wheat&gt;" in text and "7,8" in text
    assert "codex/farms?id=62559" in text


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
    assert "ref=operations" in text and "farm=62559" in text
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
