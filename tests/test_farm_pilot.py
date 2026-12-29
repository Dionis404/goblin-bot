"""A production bot pilot must expose nothing to other farmers."""
from unittest.mock import AsyncMock,MagicMock
from datetime import datetime,timezone

import pytest
from aiogram.types import BotCommand,MenuButtonWebApp,WebAppInfo

from bot import main, handlers, farm_notifications as ui, miniapp_api as api
from bot.keyboards import menu_keyboard
from shared import config, farm_notifications as prefs
from jobs import farm_notifications as job
from tests.test_miniapp_api import signed, TOKEN, NOW, UID, settings
from aiohttp.test_utils import TestClient,TestServer

OWNER=UID
OTHER=OWNER+1
FARM=62559


@pytest.fixture(autouse=True)
def restrict(monkeypatch):
    monkeypatch.setattr(config,"FARM_NOTIFICATIONS_ENABLED",True)
    monkeypatch.setattr(config,"FARM_FEATURE_PUBLIC",False)
    monkeypatch.setattr(config,"FARM_FEATURE_TEST_IDS",{FARM})
    monkeypatch.setattr(config,"ADMIN_TELEGRAM_IDS",{OWNER})
    monkeypatch.setattr(config,"MINIAPP_API_ENABLED",True)
    monkeypatch.setattr(config,"MINIAPP_URL","https://dev.goblincodex.fun/miniapp")


def test_only_bound_admin_farm():
    assert config.farm_feature_allowed(FARM,OWNER)
    assert not config.farm_feature_allowed(FARM,OTHER)
    assert not config.farm_feature_allowed(12345,OWNER)
    assert not config.farm_feature_allowed(12345,OTHER)
    assert len(menu_keyboard(False).inline_keyboard)==1
    assert len(menu_keyboard(False,True).inline_keyboard)==2
    assert menu_keyboard(False,True).inline_keyboard[0][0].web_app.url=="https://dev.goblincodex.fun/miniapp"
    assert handlers._farm_access({"farm_id":FARM,"telegram_id":OWNER})
    assert not handlers._farm_access({"farm_id":FARM,"telegram_id":OTHER})


@pytest.mark.asyncio
async def test_personal_menu_never_global(monkeypatch):
    bot=MagicMock(set_my_commands=AsyncMock(),set_chat_menu_button=AsyncMock(return_value=True),get_chat_menu_button=AsyncMock(return_value=MenuButtonWebApp(text="Моя ферма",web_app=WebAppInfo(url=config.MINIAPP_URL))))
    lookup=AsyncMock(return_value={"farm_id":FARM,"telegram_id":OWNER})
    monkeypatch.setattr(main.db,"get_farmer_by_farm",lookup)
    assert await main.configure_farm_menu(bot,[BotCommand(command="start",description="Start")]) is True
    lookup.assert_awaited_once_with(FARM)
    bot.set_chat_menu_button.assert_awaited_once()
    assert bot.set_chat_menu_button.await_args.kwargs["chat_id"]==OWNER
    assert bot.set_my_commands.await_args.kwargs["scope"].chat_id==OWNER
    lookup.return_value={"farm_id":FARM,"telegram_id":OTHER}
    assert await main.configure_farm_menu(bot,[]) is False
    assert bot.set_chat_menu_button.await_count==1


@pytest.mark.asyncio
async def test_command_other_farm_no_settings(monkeypatch):
    monkeypatch.setattr(ui.db,"get_farmer_by_telegram",AsyncMock(return_value={"farm_id":12345,"telegram_id":OTHER}))
    get=AsyncMock()
    monkeypatch.setattr(prefs,"get_settings",get)
    msg=MagicMock(answer=AsyncMock())
    msg.from_user.id=OTHER
    await ui.cmd_farm_notify(msg)
    get.assert_not_awaited()
    assert "тестирование" in msg.answer.await_args.args[0]


@pytest.mark.asyncio
async def test_worker_denies_other_farms_before_data_or_queue():
    conn=MagicMock(fetchval=AsyncMock(),execute=AsyncMock())
    bot=MagicMock(send_message=AsyncMock())
    for row in ({"farm_id":FARM,"telegram_id":OTHER},{"farm_id":12345,"telegram_id":OWNER}):
        assert await job.handle_row(conn,bot,row,datetime.now(timezone.utc),1)==0
    conn.execute.assert_not_awaited()
    conn.fetchval.assert_not_awaited()
    bot.send_message.assert_not_awaited()


@pytest.mark.asyncio
async def test_verified_other_telegram_id_cannot_get_or_write(monkeypatch):
    monkeypatch.setattr(api.config,"BOT_TOKEN",TOKEN)
    monkeypatch.setattr(api.time,"time",lambda: NOW)
    monkeypatch.setattr(api.db,"get_farmer_by_telegram",AsyncMock(return_value={"farm_id":FARM,"telegram_id":OTHER,"game_username":"Other","tickets_tracked":False}))
    get,save=AsyncMock(),AsyncMock()
    monkeypatch.setattr(prefs,"get_settings",get)
    monkeypatch.setattr(prefs,"save_preferences",save)
    async with TestClient(TestServer(api.create_app())) as client:
        for body in ({"initData":signed(uid=OTHER)},{"initData":signed(uid=OTHER),"settings":settings()}):
            result=await client.post("/miniapp/account",json=body)
            assert result.status==403
            assert await result.json()=={"status":"forbidden"}
    get.assert_not_awaited()
    save.assert_not_awaited()


@pytest.mark.asyncio
async def test_pilot_owner_gets_account(monkeypatch):
    monkeypatch.setattr(api.config,"BOT_TOKEN",TOKEN)
    monkeypatch.setattr(api.time,"time",lambda: NOW)
    monkeypatch.setattr(api.db,"get_farmer_by_telegram",AsyncMock(return_value={"farm_id":FARM,"telegram_id":OWNER,"game_username":"Dionis","tickets_tracked":True}))
    monkeypatch.setattr(prefs,"get_settings",AsyncMock(return_value={"enabled":False,"categories":["crops"],"utc_offset":300,"quiet_start":None,"quiet_end":None,"revision":0}))
    async with TestClient(TestServer(api.create_app())) as client:
        result=await client.post("/miniapp/account",json={"initData":signed(uid=OWNER)})
        assert result.status==200
        assert (await result.json())["account"]["farmId"]==str(FARM)


@pytest.mark.asyncio
async def test_health_exposes_only_pilot_flags():
    async with TestClient(TestServer(api.create_app(pilot_menu_ready=True))) as client:
        response=await client.get("/miniapp/health")
        assert response.status==200
        assert await response.json()=={"status":"ready","pilot":True,"menuReady":True,"notificationsAvailable":True,"profitableDeliveriesOnly":True,"fastTimers":True,"socialReminders":True,"notificationCategories":33}
