"""Private HTTP bridge for the GoblinCodex Telegram Mini App.

Only signed Telegram initData is trusted. The web server is on shared-net,
no published host port and no bot token sent to the website/browser.
https://core.telegram.org/bots/webapps#validating-data-received-via-the-mini-app
"""
import hashlib
import hmac
import json
import logging
import time
from urllib.parse import parse_qsl

from aiohttp import web
from shared import config, db, farm_notifications as prefs

log = logging.getLogger(__name__)
MAX_AUTH_AGE = 3600
MAX_BODY = 24 * 1024


def verified_user(init_data, token, now=None):
    if not isinstance(init_data, str) or not token or len(init_data) > 16000:
        return None
    try:
        pairs = parse_qsl(init_data, strict_parsing=True, keep_blank_values=True,
                          max_num_fields=40, encoding="utf-8", errors="strict")
        fields = dict(pairs)
        if len(pairs) != len(fields):
            return None
        received = fields.pop("hash")
        if len(received) != 64 or any(c not in "0123456789abcdef" for c in received):
            return None
        check = "\n".join(f"{key}={value}" for key, value in sorted(fields.items()))
        secret = hmac.new(b"WebAppData", token.encode(), hashlib.sha256).digest()
        expected = hmac.new(secret, check.encode(), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(received, expected):
            return None
        timestamp = int(fields["auth_date"])
        age = (time.time() if now is None else now) - timestamp
        if age < -30 or age > MAX_AUTH_AGE:
            return None
        user = json.loads(fields["user"])
        uid = user.get("id")
        return uid if type(uid) is int and 0 < uid < 2**52 else None
    except (ValueError, KeyError, TypeError, AttributeError, UnicodeError):
        return None


def validate_preferences(value):
    """Only these explicit fields can be changed; IDs are never accepted."""
    keys = {"enabled", "categories", "utcOffset", "quietStart", "quietEnd", "revision"}
    if not isinstance(value, dict) or not (keys<=set(value)<=keys|{"fastMode","socialReminderMinute"}):
        return None
    cats = value["categories"]
    start, end, offset, revision = (value[x] for x in ("quietStart","quietEnd","utcOffset","revision"))
    if ("fastMode" in value and type(value["fastMode"]) is not bool
        or type(value["enabled"]) is not bool or not isinstance(cats, list)
        or len(cats)>len(prefs.CATEGORIES) or any(type(c) is not str or c not in prefs.CATEGORIES for c in cats)
        or len(cats)!=len(set(cats)) or type(offset) is not int or not -720<=offset<=840
        or type(revision) is not int or not 0<=revision<2**53):
        return None
    reminder=value.get("socialReminderMinute")
    if reminder is not None and (type(reminder) is not int or not 0<=reminder<1440):
        return None
    if start is not None or end is not None:
        if type(start) is not int or type(end) is not int or not 0<=start<1440 or not 0<=end<1440 or start==end:
            return None
    return value


def settings_json(row):
    return {"enabled":row["enabled"],"categories":list(row["categories"]),
            "utcOffset":row["utc_offset"],"quietStart":row["quiet_start"],
            "quietEnd":row["quiet_end"],"revision":row["revision"],"fastMode":bool(row.get("fast_mode",True)),
            "socialReminderMinute":row.get("social_reminder_minute")}


def reply(data, status=200):
    return web.json_response(data,status=status,headers={"Cache-Control":"no-store","X-Content-Type-Options":"nosniff"})


async def account(request):
    if request.content_type != "application/json":
        return reply({"status":"invalid"},415)
    try:
        body = await request.json()
    except Exception:
        return reply({"status":"invalid"},400)
    if not isinstance(body,dict) or not set(body)<= {"initData","settings"}:
        return reply({"status":"invalid"},400)
    uid = verified_user(body.get("initData"),config.BOT_TOKEN)
    if uid is None:
        return reply({"status":"unauthorized"},401)
    update = "settings" in body
    if update and not config.FARM_NOTIFICATIONS_ENABLED:
        return reply({"status":"unavailable"},503)
    farmer = await db.get_farmer_by_telegram(uid)
    if farmer is None:
        return reply({"status":"unbound"},404)
    if not config.farm_feature_allowed(farmer["farm_id"],uid):
        return reply({"status":"forbidden"},403)
    if update:
        patch = validate_preferences(body["settings"])
        if patch is None:
            return reply({"status":"invalid"},400)
        row = await prefs.save_preferences(uid,patch)
        if row is None:
            # Settings were concurrently changed (e.g. old inline bot menu).
            latest = await prefs.get_settings(uid)
            return reply({"status":"conflict","settings":settings_json(latest)} if latest else {"status":"unbound"},409 if latest else 404)
    else:
        row = await prefs.get_settings(uid)
        if row is None:
            return reply({"status":"unbound"},404)
    return reply({"status":"ready","account":{"farmId":str(farmer["farm_id"]),
                  "name":farmer["game_username"] or f"Ферма #{farmer['farm_id']}",
                  "ticketsTracked":bool(farmer["tickets_tracked"])},
                  "available":config.FARM_NOTIFICATIONS_ENABLED,"settings":settings_json(row),
                  "diagnostics":prefs.notification_diagnostics(row)})


@web.middleware
async def protect(request, handler):
    try:
        return await handler(request)
    except web.HTTPRequestEntityTooLarge:
        return reply({"status":"invalid"},413)
    except Exception:
        # Never log initData, token or body. Backend issues must not break bot polling.
        log.warning("Mini App account endpoint unavailable",exc_info=False)
        return reply({"status":"unavailable"},503)


PILOT_MENU_READY = web.AppKey("pilot_menu_ready", bool)


async def health(request):
    # No personal data, IDs, secrets, or settings. Only an internal readiness
    # flag based on the verified Telegram menu registration during startup.
    return reply({"status":"ready","pilot":not config.FARM_FEATURE_PUBLIC,
                  "menuReady":request.app[PILOT_MENU_READY],
                  "notificationsAvailable":config.FARM_NOTIFICATIONS_ENABLED,
                  "profitableDeliveriesOnly":True,"fastTimers":True,"socialReminders":True,"notificationCategories":len(prefs.CATEGORIES)})


def create_app(pilot_menu_ready=False):
    app=web.Application(client_max_size=MAX_BODY,middlewares=[protect])
    app[PILOT_MENU_READY]=bool(pilot_menu_ready)
    app.router.add_post("/miniapp/account",account)
    app.router.add_get("/miniapp/health",health)
    return app


async def start_api(pilot_menu_ready=False):
    if not config.MINIAPP_API_ENABLED:
        return None
    runner = web.AppRunner(create_app(pilot_menu_ready), access_log=None)
    await runner.setup()
    try:
        await web.TCPSite(runner,"0.0.0.0",config.MINIAPP_API_PORT).start()
    except BaseException:
        await runner.cleanup()
        raise
    log.info("Mini App internal API ready")
    return runner
