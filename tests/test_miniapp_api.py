import hashlib
import hmac
import json
from urllib.parse import urlencode

import pytest
from aiohttp.test_utils import TestClient,TestServer
from unittest.mock import AsyncMock

from bot import miniapp_api as api
from shared import farm_notifications as prefs

@pytest.fixture(autouse=True)
def public_mode_for_existing_tests(monkeypatch):
    monkeypatch.setattr(api.config,"FARM_FEATURE_PUBLIC",True)


TOKEN="123456:synthetic-token"
NOW=1798459200
UID=2**40+123


def signed(uid=UID,auth_date=NOW,**extra):
    fields={"auth_date":str(auth_date),"user":json.dumps({"id":uid,"first_name":"Тест"},separators=(",",":"),ensure_ascii=False),"query_id":"AA-test",**extra}
    secret=hmac.new(b"WebAppData",TOKEN.encode(),hashlib.sha256).digest()
    fields["hash"]=hmac.new(secret,"\n".join(f"{k}={v}" for k,v in sorted(fields.items())).encode(),hashlib.sha256).hexdigest()
    return urlencode(fields)


def settings(**overrides):
    return {"enabled":True,"categories":["crops","mining"],"utcOffset":300,"quietStart":0,"quietEnd":480,"revision":0,**overrides}


def row(**overrides):
    return {"enabled":False,"categories":["crops","mining"],"utc_offset":180,"quiet_start":None,"quiet_end":None,"revision":0,**overrides}


def test_signed_init_data():
    assert api.verified_user(signed(),TOKEN,NOW)==UID
    assert api.verified_user(signed(signature="telegram-signature"),TOKEN,NOW)==UID
    assert api.verified_user(signed(),TOKEN+"wrong",NOW) is None
    assert api.verified_user(signed(uid=2**52),TOKEN,NOW) is None
    assert api.verified_user(signed(uid=True),TOKEN,NOW) is None


@pytest.mark.parametrize("data",[
    signed().replace("AA-test","tampered"),signed()+"&user=%7B%22id%22%3A1%7D",
    signed(auth_date=NOW-3601),signed(auth_date=NOW+31),"","user=1&hash=not-valid",
    "hash=abc&hash=abc",
])
def test_bad_or_expired_init_data(data):
    assert api.verified_user(data,TOKEN,NOW) is None


@pytest.mark.parametrize("patch",[
    settings(categories=["unknown"]),settings(categories=["crops","crops"]),
    settings(enabled=1),settings(utcOffset=841),settings(quietEnd=0),settings(quietEnd=None),
    settings(quietStart=True),settings(revision=-1),settings(farmId="999"),settings(telegramId=1)
])
def test_reject_invalid_settings(patch):
    assert api.validate_preferences(patch) is None


@pytest.mark.asyncio
async def test_real_http_account_and_save(monkeypatch):
    monkeypatch.setattr(api.config,"BOT_TOKEN",TOKEN)
    monkeypatch.setattr(api.time,"time",lambda: NOW)
    monkeypatch.setattr(api.config,"FARM_NOTIFICATIONS_ENABLED",True)
    bound=AsyncMock(return_value={"farm_id":62559,"game_username":"Test Farm","tickets_tracked":True})
    current=AsyncMock(return_value=row())
    save=AsyncMock(return_value=row(enabled=True,utc_offset=300,quiet_start=0,quiet_end=480,revision=1))
    monkeypatch.setattr(api.db,"get_farmer_by_telegram",bound)
    monkeypatch.setattr(prefs,"get_settings",current)
    monkeypatch.setattr(prefs,"save_preferences",save)
    async with TestClient(TestServer(api.create_app())) as client:
        r=await client.post("/miniapp/account",json={"initData":signed()})
        assert r.status==200
        data=await r.json()
        assert data["account"]=={"farmId":"62559","name":"Test Farm","ticketsTracked":True}
        assert "telegram_id" not in json.dumps(data)
        assert data["diagnostics"]["mode"]=="disabled"
        assert "notified" not in data["diagnostics"]
        assert "lastDeliveryStatus" in data["diagnostics"]
        assert r.headers["Cache-Control"]=="no-store"
        bound.assert_awaited_once_with(UID)
        r=await client.post("/miniapp/account",json={"initData":signed(),"settings":settings()})
        assert r.status==200 and (await r.json())["settings"]["revision"]==1
        save.assert_awaited_once_with(UID,settings())
        # User cannot supply another farm or Telegram ID even with valid initData.
        r=await client.post("/miniapp/account",json={"initData":signed(),"settings":settings(farmId="1")})
        assert r.status==400
        assert save.await_count==1
        r=await client.post("/miniapp/account",json={"initData":signed().replace("AA-test","tamper")})
        assert r.status==401 and bound.await_count==3
        save.return_value=None
        r=await client.post("/miniapp/account",json={"initData":signed(),"settings":settings()})
        assert r.status==409 and (await r.json())["status"]=="conflict"


@pytest.mark.asyncio
async def test_unbound_and_disabled_cannot_write(monkeypatch):
    monkeypatch.setattr(api.config,"BOT_TOKEN",TOKEN)
    monkeypatch.setattr(api.time,"time",lambda: NOW)
    monkeypatch.setattr(api.config,"FARM_NOTIFICATIONS_ENABLED",True)
    monkeypatch.setattr(api.db,"get_farmer_by_telegram",AsyncMock(return_value=None))
    save=AsyncMock()
    monkeypatch.setattr(prefs,"save_preferences",save)
    async with TestClient(TestServer(api.create_app())) as client:
        r=await client.post("/miniapp/account",json={"initData":signed(),"settings":settings()})
        assert r.status==404
        save.assert_not_awaited()
        monkeypatch.setattr(api.config,"FARM_NOTIFICATIONS_ENABLED",False)
        r=await client.post("/miniapp/account",json={"initData":signed(),"settings":settings()})
        assert r.status==503
        save.assert_not_awaited()

def test_validate_fast_mode_backward_compatible():
    assert api.validate_preferences(settings(fastMode=True))["fastMode"] is True
    assert api.validate_preferences(settings(fastMode=False))["fastMode"] is False
    assert api.validate_preferences(settings(fastMode=1)) is None
    assert api.validate_preferences(settings())==settings()


def test_social_reminder_preference_is_optional_and_validated():
    assert api.validate_preferences(settings(socialReminderMinute=1200))["socialReminderMinute"]==1200
    assert api.validate_preferences(settings(socialReminderMinute=None))["socialReminderMinute"] is None
    for value in (True, -1, 1440, "20:00", 1.5):
        assert api.validate_preferences(settings(socialReminderMinute=value)) is None
    assert api.validate_preferences(settings())==settings()
