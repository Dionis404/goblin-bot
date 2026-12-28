"""Read-only, bounded readiness notifications using the shared collector cache.

Projection is bundled from GoblinCodex. Never call SFL directly from this job.
A notification requires a snapshot captured after the timer became ready.
"""
import asyncio
import html
import hashlib
import json
import logging
import math
import time
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path

import aiohttp

from aiogram.exceptions import TelegramForbiddenError, TelegramRetryAfter, TelegramBadRequest
from shared import config, db, farm_notifications as prefs

log = logging.getLogger(__name__)
ENGINE = Path(__file__).resolve().parent.parent / "readiness" / "engine.mjs"
POLL_SEC = 30
FRESH = timedelta(minutes=5)
DISCOVER = timedelta(minutes=10)
RETRY_REQUEST = timedelta(minutes=5)
MAX_REQUESTS_PER_PASS = 1
MAX_QUEUE = 5
MAX_SUBSCRIBERS = 20
LOCK = 0x60B12


def classify(row):
    group, name, facility, action = (row.get(k) for k in ("group","name","facility","action"))
    if action in ("Остров закроется","Остров откроется") or (group=="deliveries" and name=="Telegram"):
        return None  # not a verified collectible/reward
    if group == "deliveries":
        return "deliveries" if facility == "Profitable Delivery" and finite(row.get("profit")) and row["profit"] > 0 else None
    if group == "mining":
        return "salt" if name=="Salt" else "mining"
    if group == "animals":
        return "pets" if facility=="Pet House" else "animals"
    if group != "production":
        return group if group in prefs.CATEGORIES else None
    if facility == "Beehive": return "honey"
    if facility in ("Fire Pit","Kitchen","Smoothie Shack","Bakery","Deli","Fish Market"): return "cooking"
    if facility in ("Compost Bin","Turbo Composter","Premium Composter"): return "compost"
    if facility == "Crop Machine": return "machine"
    if facility == "Crafting Box": return "craft"
    if facility in ("Aging Shed","Aging Rack","Fermentation Rack","Fermentation Barrel","Spice Rack","Fermentation"): return "ferment"
    if facility == "Crab Traps": return "traps"
    if facility == "Cave": return "cave"
    if facility == "Lava Pit": return "obsidian"
    if facility == "Power Skills": return "power"
    return "other"


def live_snapshot(data):
    # The collector's nightly dump writes only {id, farm} and stamps ingestion
    # time, not the live fetch time. Reject that wrapper for alerts.
    return isinstance(data,dict) and isinstance(data.get('farm'),dict) and any(k in data for k in ('updatedAt','nft_id'))


def finite(value):
    return isinstance(value,(int,float)) and not isinstance(value,bool) and math.isfinite(value)


def get_events(timers, categories, captured):
    """Stable due-time buckets preserve completed cycles across snapshots.
    Immediate state actions (at=0) are keyed by visible action/target and count.
    Quantity is never inferred from number of objects.
    """
    now_ms = int(captured.timestamp()*1000)
    events = {}
    next_at = None
    for row in timers:
        if not isinstance(row,dict):
            continue
        category = classify(row)
        at,count = row.get("at"), row.get("count")
        if category not in categories or not finite(at) or at < 0 or not finite(count) or count <= 0 or count > 10000:
            continue
        if at > now_ms:
            next_at = at if next_at is None else min(next_at,at)
            continue
        fields = [category, *(str(row.get(k) or "")[:120] for k in ("name","label","action","facility")),int(at)]
        if at==0 and row.get("action") in ("Открыть сундук","Дневная награда"):
            fields.append(captured.date().isoformat())
        key = json.dumps(fields,ensure_ascii=False,separators=(",",":"))
        quantity = row.get("quantity")
        if not finite(quantity) or quantity<0:
            quantity=None
        previous = events.get(key)
        if previous:
            previous["count"] += int(count)
            previous["quantity"] = previous["quantity"]+quantity if previous["quantity"] is not None and quantity is not None and previous["quantityType"]==row.get("quantityType") else None
            previous["approx"] = previous["approx"] or bool(row.get("approx"))
            if category=="deliveries": previous["profit"]+=row["profit"]
        else:
            events[key] = {"category":category,"label":fields[2] or fields[1],"action":fields[3],
                           "count":int(count),"quantity":quantity,"quantityType":row.get("quantityType"),
                           "approx":bool(row.get("approx")),"profit":row.get("profit") if category=="deliveries" else None,"requirements":row.get("requirements") if category=="deliveries" else None}
    return events,next_at


def new_events(events, notified):
    """Only newly ready objects; a smaller observed bucket resets its count.
    Persist current states, not permanent notification IDs. When a cycle is
    harvested, the old timestamp disappears and the following cycle can notify.
    """
    deltas=[]
    for key,row in events.items():
        old=notified.get(key,0)
        if not finite(old) or old<0:
            old=0
        delta=row["count"]-int(old)
        if delta>0:
            # Partial group: total quantity cannot be apportioned reliably.
            deltas.append({**row,"count":delta,"quantity":row["quantity"] if old==0 else None})
    return deltas,{key:row["count"] for key,row in events.items()}


def _num(value):
    return f"{value:,.3f}".rstrip("0").rstrip(".").replace(","," ").replace(".",",")


def notification_text(farm_id, rows, captured, offset):
    """One bounded summary; link to the full live farm dashboard."""
    grouped=defaultdict(list)
    for row in rows:
        grouped[row["category"]].append(row)
    tz=timezone(timedelta(minutes=offset))
    stamp=captured.astimezone(tz).strftime("%d.%m %H:%M")
    head=f"🌻 <b>На ферме есть готовые дела</b>\nФерма #{farm_id} · Данные {stamp} (UTC{prefs.format_offset(offset)})\n"
    body=[]
    any_approx=False
    for category,title in prefs.CATEGORIES.items():
        values=grouped.get(category)
        if not values: continue
        body.append("\n<b>"+title+"</b>")
        # Identical labels/actions from several times can be summarized together.
        combined={}
        for item in values:
            key=(item["label"],item["action"],item["quantityType"],item["approx"],item.get("requirements"))
            prev=combined.get(key)
            if prev:
                prev["count"]+=item["count"]
                prev["quantity"]=prev["quantity"]+item["quantity"] if prev["quantity"] is not None and item["quantity"] is not None else None
                if category=="deliveries": prev["profit"]+=item["profit"]
            else:
                combined[key]=dict(item)
        for item in combined.values():
            label=html.escape(item["label"][:100])
            if category=="deliveries":
                details=html.escape((item.get("requirements") or "")[:180])
                line=f"• {label} · +{_num(item['profit'])} FLOWER"
                if details:line+=f" · {details}"
                body.append(line)
                continue
            action=html.escape(item["action"][:100])
            count=item['count']
            unit='объектов' if 11<=count%100<=14 else 'объект' if count%10==1 else 'объекта' if 2<=count%10<=4 else 'объектов'
            line=f"• {label}"
            if count>1 or not action: line+=f" · {count} {unit}"
            if action: line+=f" · {action}"
            q=item["quantity"]
            if q is not None and item["quantityType"] in ("exact","expected","base","charges","tiles"):
                qualifier={"expected":"≈ ","base":"база ","charges":"","tiles":"","exact":""}[item["quantityType"]]
                unit={"charges":"зарядов","tiles":"клеток"}.get(item["quantityType"],"шт.")
                line+=f" · {qualifier}{_num(q)} {unit}"
            if item["approx"]: any_approx=True
            body.append(line)
    site = 'https://sfl.goblincodex.fun' if config.FARM_FEATURE_PUBLIC else 'https://dev.goblincodex.fun'
    tail=("\n\nВремя некоторых механик расчётное." if any_approx else "")+f'\n<a href="{site}/codex/farms?id={farm_id}">Открыть ферму на сайте</a>'
    if grouped.get("deliveries"):
        tail=f'\nОценка доставок: медиана цен за 7 дней, монеты в эквиваленте FLOWER.\n<a href="{site}/codex?tab=mechanics&amp;ref=operations&amp;farm={farm_id}">Посмотреть заказы</a>'+tail
    # Telegram counts length after HTML processing; conservative raw size limit.
    text=head
    truncated=False
    for line in body:
        if len(text)+len(line)+len(tail)+60>3500:
            truncated=True
            break
        text+="\n"+line
    if truncated: text+="\n… Остальные позиции на странице фермы."
    return text+tail


def profitable_delivery_rows(payload,captured):
    """Validate the site's valuation for the EXACT snapshot we are processing.
    None = valuation unavailable; [] = verified no profitable deliveries.
    Prices never fall back to raw readiness or unknown costs."""
    try:
        if payload.get("status")!="ready" or datetime.fromisoformat(payload["capturedAt"].replace("Z","+00:00"))!=captured:
            return None
        orders=payload["orders"]
        if not isinstance(orders,list) or len(orders)>100:return None
        result=[]
        for o in orders:
            npc,at,profit,cost,reward=o["npc"],o["readyAt"],o["profit"],o["cost"],o["reward"]
            if not isinstance(npc,str) or not npc or len(npc)>100 or not all(finite(v) for v in (at,profit,cost,reward)) or at<0 or at>captured.timestamp()*1000 or profit<=0 or cost<0 or reward<=0 or not math.isclose(reward-cost,profit,rel_tol=1e-8,abs_tol=1e-9):
                return None
            items=o["items"]
            if not isinstance(items,list) or not items or len(items)>50:return None
            values=[]
            for item in items:
                name,qty=item["name"],item["required"]
                if not isinstance(name,str) or not name or len(name)>100 or not finite(qty) or qty<=0:return None
                values.append((name,qty))
            digest=hashlib.sha256(json.dumps(sorted(values),ensure_ascii=False,separators=(",",":")).encode()).hexdigest()[:20]
            result.append({"group":"deliveries","facility":"Profitable Delivery","name":npc+":"+digest,"label":npc.capitalize(),"action":"Сдать заказ","at":at,"count":1,"profit":profit,"requirements":", ".join(f"{_num(qty)} {name}" for name,qty in values),"approx":True})
        return result
    except (AttributeError,KeyError,ValueError,TypeError,OverflowError):
        return None


async def fetch_profitable_deliveries(farm_id,captured):
    # Existing shared Docker network; never call the game or trust a user URL.
    host="astro-dev" if config.PILOT_RELEASE else "astro"
    url=f"http://{host}:4321/api/farm-profile.json"
    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=18),trust_env=False) as session:
            async with session.get(url,params={"id":str(farm_id),"view":"profitable-deliveries"},allow_redirects=False) as response:
                if response.status!=200:return None
                raw=bytearray()
                async for chunk in response.content.iter_chunked(16384):
                    raw.extend(chunk)
                    if len(raw)>256*1024:return None
                return profitable_delivery_rows(json.loads(raw),captured)
    except (aiohttp.ClientError,asyncio.TimeoutError,ValueError):
        return None


def last_quiet_end(now,offset,start,end):
    if start is None or end is None or start==end:return None
    local=now.astimezone(timezone(timedelta(minutes=offset)))
    stop=local.replace(hour=end//60,minute=end%60,second=0,microsecond=0)
    if stop>local:stop-=timedelta(days=1)
    return stop.astimezone(timezone.utc)


async def project(snapshot,captured):
    # The engine is a pure local JS program. No shell, no internet, no credentials.
    data=json.dumps({"snapshot":snapshot,"now":int(captured.timestamp()*1000)},ensure_ascii=False).encode()+b"\n"
    if len(data)>16*1024*1024: raise ValueError("snapshot too large")
    proc=await asyncio.create_subprocess_exec("node",str(ENGINE),stdin=asyncio.subprocess.PIPE,
                                               stdout=asyncio.subprocess.PIPE,stderr=asyncio.subprocess.DEVNULL)
    try:
        out,_=await asyncio.wait_for(proc.communicate(data),timeout=15)
    except BaseException:
        if proc.returncode is None:
            proc.kill()
            await proc.wait()
        raise
    if proc.returncode or len(out)>2*1024*1024:
        raise ValueError("readiness engine failed")
    result=json.loads(out)
    if not isinstance(result.get("timers"),list):
        raise ValueError("invalid readiness result")
    return result["timers"]


async def _delay(conn,row,at,requested=None):
    await conn.execute("""
        UPDATE goblin_farm_notifications SET next_check_at=$3,
          last_requested_at=COALESCE($4,last_requested_at)
        WHERE telegram_id=$1 AND revision=$2
    """,row["telegram_id"],row["revision"],at,requested)


async def _reserve(conn,row,state,captured,next_check):
    # Persist before sending to prevent duplicate alerts after an ambiguous
    # Telegram timeout or process restart. Definitive rate-limit rejection is
    # rolled back below. User setting changes invalidate the reservation.
    return await conn.fetchval("""
        UPDATE goblin_farm_notifications SET notified=$3,last_snapshot_at=$4,next_check_at=$5
        WHERE telegram_id=$1 AND revision=$2 AND enabled
        RETURNING telegram_id
    """,row["telegram_id"],row["revision"],state,captured,next_check)


async def handle_row(conn,bot,row,now,request_budget):
    if not config.farm_feature_allowed(row["farm_id"],row["telegram_id"]):
        return 0
    start_mono=time.monotonic()
    quiet=prefs.quiet_until(now,row["utc_offset"],row["quiet_start"],row["quiet_end"])
    if quiet or not row["categories"]:
        await _delay(conn,row,quiet or now+DISCOVER)
        return 0
    captured=row["captured_at"]
    quiet_end=last_quiet_end(now,row["utc_offset"],row["quiet_start"],row["quiet_end"])
    before_quiet_end=bool(captured and quiet_end and captured<quiet_end)
    # Reuse an existing fresh snapshot exactly once. If stale, queue through
    # the collector; never issue a live SFL request or exceed global queue budget.
    if not captured or before_quiet_end or not live_snapshot(row["data"]) or captured>now+timedelta(seconds=30) or now-captured>FRESH or (row["last_snapshot_at"] and captured<=row["last_snapshot_at"]):
        last=row["last_requested_at"]
        if captured and not before_quiet_end and live_snapshot(row["data"]) and captured<=now+timedelta(seconds=30) and now-captured<FRESH:
            await _delay(conn,row,max(now+timedelta(seconds=POLL_SEC),captured+FRESH))
            return 0
        if request_budget>0 and (last is None or now-last>=RETRY_REQUEST):
            # Shared collector queue, limited even if many new subscribers.
            count=await conn.fetchval("SELECT count(*) FROM farm_refresh_queue")
            if count<MAX_QUEUE:
                await conn.execute("INSERT INTO farm_refresh_queue(farm_id) VALUES($1) ON CONFLICT(farm_id) DO NOTHING",row["farm_id"])
                await _delay(conn,row,now+timedelta(seconds=45),now)
                return 1
        await _delay(conn,row,now+timedelta(seconds=60))
        return 0
    timers=await project(row["data"],captured)
    delivery_unknown=False
    if "deliveries" in row["categories"]:
        delivery_rows=await fetch_profitable_deliveries(row["farm_id"],captured)
        if delivery_rows is None:delivery_unknown=True
        else:timers+=delivery_rows
    events,nearest=get_events(timers,set(row["categories"]),captured)
    new,state=new_events(events,row["notified"] or {})
    if delivery_unknown:
        # A temporary pricing failure is not proof that previously announced
        # deliveries disappeared. Preserve their deduplication state.
        state.update({key:value for key,value in (row["notified"] or {}).items() if key.startswith('["deliveries",')})
    next_check=now+(FRESH if delivery_unknown else DISCOVER)
    if nearest is not None:
        due=datetime.fromtimestamp(nearest/1000,timezone.utc)
        next_check=min(next_check,max(now+timedelta(seconds=POLL_SEC),captured+FRESH,due))
    stop=prefs.quiet_until(now+timedelta(seconds=time.monotonic()-start_mono),row["utc_offset"],row["quiet_start"],row["quiet_end"])
    if stop:
        await _delay(conn,row,stop)
        return 0
    if not await _reserve(conn,row,state,captured,next_check):
        return 0
    if new:
        try:
            from aiogram.types import InlineKeyboardMarkup, InlineKeyboardButton, WebAppInfo
            if config.MINIAPP_URL and config.MINIAPP_API_ENABLED:
                sep="&" if "?" in config.MINIAPP_URL else "?"
                keyboard=[[InlineKeyboardButton(text="🌻 Моя ферма",web_app=WebAppInfo(url=config.MINIAPP_URL))],
                          [InlineKeyboardButton(text="⚙️ Настроить уведомления",web_app=WebAppInfo(url=config.MINIAPP_URL+sep+"tab=notify"))]]
            else:
                keyboard=[[InlineKeyboardButton(text="⚙️ Настроить уведомления",callback_data="farm_notify:menu")]]
            await bot.send_message(row["telegram_id"],notification_text(row["farm_id"],new,captured,row["utc_offset"]),
                reply_markup=InlineKeyboardMarkup(inline_keyboard=keyboard),
                disable_web_page_preview=True)
        except TelegramRetryAfter as exc:
            # Telegram explicitly rejected the request, so retry on a new pass.
            await conn.execute("""
                UPDATE goblin_farm_notifications SET notified=$3,last_snapshot_at=$4,
                  next_check_at=$5 WHERE telegram_id=$1 AND revision=$2
            """,row["telegram_id"],row["revision"],row["notified"],row["last_snapshot_at"],
                now+timedelta(seconds=max(POLL_SEC,exc.retry_after)))
        except TelegramForbiddenError:
            await conn.execute("UPDATE goblin_farm_notifications SET enabled=false,revision=revision+1 WHERE telegram_id=$1 AND revision=$2",row["telegram_id"],row["revision"])
        except TelegramBadRequest:
            log.warning("Farm readiness message rejected for a subscriber")
        except Exception:
            # Network outcome unknown, don't retry same notification blindly.
            log.warning("Farm readiness delivery uncertain; state reserved",exc_info=True)
    return 0


async def run_once(bot):
    pool=await db.get_pool()
    async with pool.acquire() as conn:
        if not await conn.fetchval("SELECT pg_try_advisory_lock($1)",LOCK):
            return
        try:
            rows=await conn.fetch("""
                SELECT n.*,f.farm_id,c.data,c.updated_at AS captured_at
                FROM goblin_farm_notifications n
                JOIN farmers f USING (telegram_id)
                LEFT JOIN farm_cache c ON c.farm_id=f.farm_id
                WHERE n.enabled AND n.next_check_at<=now()
                  AND ($2::boolean OR (f.farm_id=ANY($3::bigint[]) AND f.telegram_id=ANY($4::bigint[])))
                ORDER BY n.next_check_at,n.telegram_id LIMIT $1
            """,MAX_SUBSCRIBERS,config.FARM_FEATURE_PUBLIC,list(config.FARM_FEATURE_TEST_IDS),list(config.ADMIN_TELEGRAM_IDS))
            budget=MAX_REQUESTS_PER_PASS
            for row in rows:
                now=datetime.now(timezone.utc)
                try:
                    budget-=await handle_row(conn,bot,row,now,budget)
                except Exception:
                    log.warning("Farm readiness check failed",exc_info=True)
                    await _delay(conn,row,now+timedelta(minutes=5))
        finally:
            await conn.execute("SELECT pg_advisory_unlock($1)",LOCK)


async def run_loop(bot):
    if not config.FARM_NOTIFICATIONS_ENABLED:
        return
    while True:
        try:
            await run_once(bot)
        except Exception:
            log.warning("Farm readiness loop failed",exc_info=True)
        await asyncio.sleep(POLL_SEC)
