"""Read-only, bounded readiness notifications using the shared collector cache.

Projection is bundled from GoblinCodex. Never call SFL directly from this job.
Timed forecasts may be sent from a recent live snapshot in fast pilot mode.
Non-timed events and strict mode require a confirmed fresh snapshot.
"""
import asyncio
import html
import hashlib
import json
import logging
import math
import time
from collections import defaultdict, OrderedDict
from datetime import datetime, timedelta, timezone
from pathlib import Path

import aiohttp

from aiogram.exceptions import TelegramForbiddenError, TelegramRetryAfter, TelegramBadRequest
from shared import config, db, farm_notifications as prefs
from shared import pete_quests

log = logging.getLogger(__name__)
ENGINE = Path(__file__).resolve().parent.parent / "readiness" / "engine.mjs"
ROUTINE_ENGINE = ENGINE.with_name("routine.mjs")
POLL_SEC = 15
COALESCE_MS = 45_000
FRESH = timedelta(minutes=5)
DISCOVER = timedelta(minutes=5)
FAST_REFRESH = timedelta(minutes=2)
RETRY_REQUEST = timedelta(minutes=5)
FORECAST_CATEGORIES = frozenset({"crops","fruit","greenhouse","mining","salt","honey","animals","pets","flowers","cooking","compost","machine","craft","ferment","traps","cave","obsidian","power"})
MAX_REQUESTS_PER_PASS = 1
MAX_QUEUE = 5
MAX_SUBSCRIBERS = 20
SCALED_SUBSCRIBERS = 100
SCALED_REQUESTS_PER_PASS = 50
SCALED_QUEUE_MAX = 400
SCALED_CONCURRENCY = 3
SCALED_IDLE = timedelta(minutes=10)
SCALED_ACTIVE = timedelta(minutes=5)
SCALED_HINT_MAX = timedelta(minutes=25)
MAX_BATCHES_PER_PASS = 4
QUIET_PREVIEW_LEAD = timedelta(minutes=30)
QUIET_PREVIEW_HORIZON = timedelta(hours=1)
TRUNCATION_NOTICE = "И ещё несколько дел на ферме."
LOCK = 0x60B12
PROJECT_CACHE_MAX = 768
PROJECT_CACHE_ROWS_MAX = 100_000
PROJECT_CACHE = OrderedDict()


def classify(row):
    group, name, facility, action = (row.get(k) for k in ("group","name","facility","action"))
    if action in ("Остров закроется","Остров откроется"):
        return None  # not a verified collectible/reward
    if group=="deliveries" and name=="Telegram":
        return "telegram_quest" if facility=="Telegram" and action=="Ежедневное задание" else None
    if group == "routine":
        return row.get("routineCategory") if row.get("routineCategory") in prefs.ROUTINE_CATEGORIES else None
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


def live_snapshot(data,captured=None):
    # Nightly dump writes {id,farm}, stamping ingestion, not live observation.
    if not isinstance(data,dict) or not isinstance(data.get("farm"),dict):return False
    marker=data.get("_collector")
    if marker is not None:
        # Future batched collector explicitly attests to the observation time,
        # without inventing game's updatedAt. Fail closed on ambiguous markers.
        if not isinstance(marker,dict) or marker.get("source")!="community_batch" or captured is None:return False
        try:
            observed=datetime.fromisoformat(marker["observedAt"].replace("Z","+00:00"))
            return observed.tzinfo is not None and abs((observed-captured).total_seconds())<=30
        except (ValueError,TypeError,KeyError,AttributeError):return False
    return any(k in data for k in ("updatedAt","nft_id"))


def weather_boundary_crossed(data, captured, now):
    """No forecast from a pre-boundary snapshot: the game may select frozen
    plots or disabled buildings at the boundary, and yields can change."""
    if not isinstance(data, dict) or not captured or now <= captured:
        return False
    farm=data.get("farm")
    if not isinstance(farm, dict):
        return False
    island=farm.get("island")
    if not isinstance(island,dict) or island.get("type") in (None,"basic"):
        return False
    weather=farm.get("weather")
    if not isinstance(weather,dict):
        return False
    low,high=captured.timestamp()*1000,now.timestamp()*1000
    for field in ("forecast","overlays"):
        events=weather.get(field)
        if not isinstance(events,list):
            continue
        for event in events[:100]:
            if isinstance(event,dict) and event.get("name") in ("flood","tornado","insectPlague","greatFreeze","beeMigration","sunshower","heavyRains","bountifulHarvest","fishFrenzy","doubleDelivery","fullMoon"):
                if any(finite(event.get(k)) and low<event[k]<=high for k in ("startAt","endAt")):
                    return True
    return False


def finite(value):
    return isinstance(value,(int,float)) and not isinstance(value,bool) and math.isfinite(value)


def get_events(timers, categories, captured, forecast_at=None, wall_at=None):
    """Stable due-time buckets preserve completed cycles across snapshots.
    Immediate state actions (at=0) are keyed by visible action/target and count.
    Quantity is never inferred from number of objects.
    """
    captured_ms = int(captured.timestamp()*1000)
    forecast_ms = int(forecast_at.timestamp()*1000) if forecast_at else captured_ms
    events = {}
    next_at = None
    for row in timers:
        if not isinstance(row,dict):
            continue
        category = classify(row)
        at,count = row.get("at"), row.get("count")
        if category not in categories or not finite(at) or at < 0 or not finite(count) or count <= 0 or count > 10000:
            continue
        routine=category in prefs.ROUTINE_CATEGORIES
        if category=="telegram_quest" and at<=0:continue
        if routine:
            expiry=row.get("validUntil")
            if not finite(expiry) or expiry<=int((wall_at or forecast_at or captured).timestamp()*1000) or not row.get("routineKey"):continue
        boundary=forecast_ms if category in FORECAST_CATEGORIES else captured_ms
        if at > boundary:
            next_at = at if next_at is None else min(next_at,at)
            continue
        predicted=at>captured_ms
        if predicted and (category not in FORECAST_CATEGORIES or row.get("confirmOnly")):continue
        fields = [category, *(str(row.get(k) or "")[:120] for k in ("name","label","action","facility")),int(at)]
        if at==0 and row.get("action") in ("Открыть сундук","Дневная награда"):
            fields.append(captured.date().isoformat())
        key=json.dumps(["routine",category,row["routineKey"],int(expiry)] if routine else fields,ensure_ascii=False,separators=(",",":"))
        quantity = row.get("quantity")
        if not finite(quantity) or quantity<0:
            quantity=None
        previous = events.get(key)
        if previous:
            previous["count"] += int(count)
            previous["quantity"] = previous["quantity"]+quantity if previous["quantity"] is not None and quantity is not None and previous["quantityType"]==row.get("quantityType") else None
            previous["approx"] = previous["approx"] or bool(row.get("approx"))
            previous["predicted"] = previous["predicted"] or predicted
            if category=="deliveries": previous["profit"]+=row["profit"]
        else:
            events[key] = {"category":category,"name":fields[1],"label":fields[2] or fields[1],"action":fields[3],"facility":fields[4],
                           "count":int(count),"quantity":quantity,"quantityType":row.get("quantityType"),
                           "approx":bool(row.get("approx")),"predicted":predicted,"profit":row.get("profit") if category=="deliveries" else None,"requirements":row.get("requirements") if category=="deliveries" else None,"detail":row.get("detail") if routine else None}
    return events,next_at


def _collection_group(category, name, action, facility):
    # Petting is one action across different pet names; other timed mechanics
    # keep item and facility identity, even when notifications are combined.
    if category=="pets" and action in ("Погладить питомца","Можно погладить"):
        return (category,"","Погладить питомца",facility)
    return (category,name,action,facility)


def defer_close_collections(timers,events,notified,selected,now):
    """Hold only newly due rows with a sibling known to mature very soon.

    Never change exact per-cycle keys or pretend future rows are ready. The
    45-second bound is anchored to the earliest unannounced deadline, rather
    than sliding forward on each poll. Other groups can still alert immediately.
    """
    now_ms=int(now.timestamp()*1000)
    candidates=defaultdict(list)
    for key,event in events.items():
        category=event["category"]
        if category not in FORECAST_CATEGORIES:continue
        old=notified.get(key,0)
        if not finite(old) or old<0:old=0
        if event["count"]<=int(old):continue
        fields=json.loads(key)
        due=fields[5]
        if due<=0:continue
        group=_collection_group(category,event["name"],event["action"],event["facility"])
        candidates[group].append((due,key))
    limits={group:min(due for due,_ in values)+COALESCE_MS for group,values in candidates.items()}
    limits={group:limit for group,limit in limits.items() if limit>now_ms}
    if not limits:return set()
    waiting=set()
    for timer in timers:
        if not isinstance(timer,dict) or timer.get("confirmOnly"):continue
        category=classify(timer)
        at,count=timer.get("at"),timer.get("count")
        if category not in selected or not finite(at) or not finite(count) or not 1<=count<=10000 or at<=now_ms:continue
        group=_collection_group(category,*(str(timer.get(k) or "")[:120] for k in ("name","action","facility")))
        limit=limits.get(group)
        if limit is not None and at<=limit:
            waiting.update(key for _,key in candidates[group])
    return waiting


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
        delta=(row["count"] if old==0 else 0) if key.startswith('["routine",') else row["count"]-int(old)
        if delta>0:
            # Partial group: total quantity cannot be apportioned reliably.
            deltas.append({**row,"eventKey":key,"count":delta,"quantity":row["quantity"] if old==0 else None})
    return deltas,{key:1 if key.startswith('["routine",') else row["count"] for key,row in events.items()}


def _num(value):
    return f"{value:,.3f}".rstrip("0").rstrip(".").replace(","," ").replace(".",",")


# User-facing copy is separate from timer/dedup rules. Keep the game names,
# count/quantity distinction and all estimates; never turn a forecast into a fact.
HEADLINES = {
    "crops":"🌻 Пора за урожаем!", "fruit":"🍎 Пора во фруктовый сад!",
    "greenhouse":"🌱 Загляни в теплицу!", "mining":"⛏ Пора за ресурсами!",
    "salt":"🧂 Пора собирать соль!", "honey":"🍯 Пора за мёдом!",
    "animals":"🐄 Животные ждут внимания", "pets":"🐾 Питомцам пора уделить внимание",
    "flowers":"🌷 Пора собирать цветы!", "cooking":"🍳 Загляни на кухню!",
    "compost":"🪱 Пора проверить компостеры!", "machine":"🚜 Пора к Crop Machine!",
    "craft":"🛠 Загляни в мастерскую!", "ferment":"🫙 Пора заглянуть в Aging Shed",
    "traps":"🦀 Проверь ловушки!", "cave":"🍄 Есть дела в пещере",
    "obsidian":"💎 Пора за обсидианом!", "power":"⚡ Проверь способности!",
    "deliveries":"📜 Выгодные доставки", "other":"🎁 Загляни за наградами",
    "daily":"🎁 Твой ежедневный сундук", "restock":"📦 Бесплатное пополнение магазина",
    "pet_food":"🐾 Питомцы ждут тебя!", "pet_fetch":"🐾 Добыча с питомцами",
    "merchant":"🍄 Торговец уже на месте!", "chores":"📜 Можно забрать награды за задания",
    "bounties":"📜 Есть что сдать по баунти", "fishing":"🎣 Ещё можно порыбачить",
    "digging":"🏖 Пора на раскопки", "weather":"🌦 Погода на ферме",
    "telegram_quest":"🎃 Новое задание от Пампкин Пита!",
    "smart":"💡 Что ещё можно сделать на ферме!",
}
# One small, task-specific sentence adds context without timestamps,
# explanations of the calculation or a generic technical footer.
READY_INTRO = {
    "crops":"Урожай поспел! Вот что можно собрать:",
    "fruit":"Фрукты поспели! Вот что можно собрать:",
    "greenhouse":"В теплице уже пора за урожаем:",
    "mining":"Ресурсы восстановились. Вот что можно добыть:",
    "salt":"Соляные участки готовы к сбору:",
    "honey":"Ульи наполнились. Можно забирать мёд:",
    "animals":"На ферме есть животные, которым пора уделить внимание:",
    "pets":"Твои питомцы ждут внимания:",
    "flowers":"Цветы уже распустились. Можно собирать:",
    "cooking":"Блюда готовы. Не забудь забрать их:",
    "compost":"Компостеры закончили работу. Можно забрать содержимое:",
    "machine":"Машина закончила выращивать урожай:",
    "craft":"В мастерской есть готовые заказы:",
    "ferment":"Есть готовая продукция:",
    "traps":"Можно проверить содержимое ловушек:",
    "cave":"В пещере появились новые дела:",
    "obsidian":"Можно забрать обсидиан из лавовых ям:",
    "power":"Есть способности, которые можно использовать снова:",
    "other":"Есть дела, которые можно выполнить:",
    "deliveries":"Нашёл доставки, на которых можно заработать:",
}
# Reminders based on the timer use invitations to act rather than
# asserting that an unobserved collection is ready.
CHECK_INTRO = {
    "crops":"Загляни на грядки и собери урожай:",
    "fruit":"Загляни в сад и собери фрукты:",
    "greenhouse":"Проверь, что выросло в теплице:",
    "mining":"Отправляйся пополнять запасы ресурсов:",
    "salt":"Загляни на соляную ферму и пополни запасы:",
    "honey":"Загляни к пчёлам за мёдом:",
    "animals":"Загляни к животным, не забудь о них:",
    "pets":"Удели немного времени своим питомцам:",
    "flowers":"Загляни на клумбы за цветами:",
    "cooking":"Загляни на кухню за блюдами:",
    "compost":"Проверь компостеры и забери содержимое:",
    "machine":"Загляни к машине за урожаем:",
    "craft":"Проверь, что можно забрать из мастерской:",
    "ferment":"Загляни за продукцией:",
    "traps":"Проверь ловушки и забери улов:",
    "cave":"Загляни в пещеру за добычей:",
    "obsidian":"Загляни к лавовым ямам за обсидианом:",
    "power":"Не забудь проверить свои способности:",
    "other":"Загляни за наградами:",
}
COUNT_WORDS = {
    "crops":("грядка","грядки","грядок"), "fruit":("участок","участка","участков"),
    "greenhouse":("горшок","горшка","горшков"), "salt":("участок","участка","участков"),
    "mining":("точка добычи","точки добычи","точек добычи"), "honey":("улей","улья","ульев"),
    "animals":("животное","животных","животных"), "pets":("питомец","питомца","питомцев"),
    "flowers":("клумба","клумбы","клумб"), "cooking":("блюдо","блюда","блюд"),
    "compost":("компостер","компостера","компостеров"), "machine":("партия","партии","партий"),
    "craft":("задание","задания","заданий"), "ferment":("партия","партии","партий"),
    "traps":("ловушка","ловушки","ловушек"), "cave":("замес","замеса","замесов"),
    "obsidian":("лавовая яма","лавовые ямы","лавовых ям"), "power":("способность","способности","способностей"),
}
ACTION_COPY = {
    "Пересадить":"Пора пересадить", "Нужно лечение":"Нужно вылечить",
    "Проснутся / нужны корм и опыт":"Пора проверить корм и опыт",
    "Можно погладить":"Можно погладить", "Погладить питомца":"Пора погладить",
    "Собрать продукцию":"Можно собрать", "Заряды для сбора":"Можно собрать",
    "Кулдаун способности":"Можно снова использовать", "Собрать":"Можно собрать",
    "Собрать урожай":"Можно собрать", "Собрать обсидиан":"Можно собрать",
    "Собрать ловушку":"Можно забрать улов", "Готовка":"Блюдо готово",
    "Переработка":"Можно забрать", "Крафт":"Можно забрать",
    "Ферментация / специи":"Можно забрать", "Выдержка рыбы":"Можно забрать рыбу",
    "Раскопать":"Можно раскопать", "Завершить строительство":"Можно завершить расширение",
    "Открыть сундук":"Можно открыть сундук", "Дневная награда":"Можно забрать награду",
    "Полный улей":"Можно собрать мёд",
}

def plural_count(count, forms):
    form=forms[2] if 11<=count%100<=14 else forms[0] if count%10==1 else forms[1] if 2<=count%10<=4 else forms[2]
    return f"{count} {form}"


def readable_amount(value, precision=3):
    if 0<value<10**(-precision):
        return "меньше "+("0,"+"0"*(precision-1)+"1")
    return f"{value:,.{precision}f}".rstrip("0").rstrip(".").replace(","," ").replace(".",",")


def _count_caption(row):
    category=row["category"]
    count=row["count"]
    if category=="mining" and row.get("name")=="Wood":
        return plural_count(count,("дерево","дерева","деревьев"))
    if category=="animals":
        words={"henHouse":("курица","курицы","кур"),"barn":("животное","животных","животных"),"pigpen":("свинья","свиньи","свиней")}.get(row.get("facility"))
        if words:return plural_count(count,words)
    if category=="cave" and row.get("action")=="Завершить строительство":
        return ""
    if category=="power" and count==1:
        return ""
    return plural_count(count,COUNT_WORDS[category]) if category in COUNT_WORDS else (f"×{count}" if count>1 else "")


def _routine_line(item, captured, offset):
    label=item["label"][:100]
    action=item["action"][:100]
    detail=(item.get("detail") or "")[:220]
    cat=item["category"]
    if cat=="daily":return "Забери сегодняшний сундук с наградой!"
    if cat=="restock":return "Можно бесплатно пополнить семена и инструменты в магазине."
    if cat=="pet_food" and action=="Можно покормить":
        return f"{label} ждёт вкусняшку"+(f": {detail}" if detail else ".")
    if cat=="pet_food" and action=="Требует внимания":
        return f"{label} ждёт твоей заботы. Сначала нужно взбодрить питомца."
    if cat=="pet_fetch":
        return f"{label}: можно отправить за ресурсами"+(f" ({detail})" if detail else ".")
    if cat=="merchant":
        return "Торговец в пещере открыт."+(f" {detail.replace('Доступно предложений:', 'Предложений:')}" if detail else "")
    if cat=="chores":
        return f"{label}: {action.lower()}"+(f". {detail}" if detail else ".")
    if cat=="bounties":
        return "Есть ресурсы для сдачи"+(f": {detail.replace(' · оцени расходы отдельно', '. Проверь, выгодно ли сдавать.')}" if detail else ".")
    if cat=="digging":
        return "Ещё можно покопать: "+plural_count(item["count"],("попытка","попытки","попыток"))+"."
    if cat=="fishing":
        return f"Осталось {plural_count(item['count'],('попытка','попытки','попыток'))} на сегодня. Проверь удочку и наживку."
    if cat=="smart":
        return ("⚠️ " if action=="Риск не успеть" else "")+label+": "+(detail or action)
    if cat=="weather":
        detail=detail.replace("Восстановление ресурсов и производство мёда ×0,5 без защиты","Без защиты ресурсы и мёд восстанавливаются вдвое медленнее").replace("Урожай культур ×0,5 без защиты","Без защиты соберёшь вдвое меньше урожая").replace("Скорость роста грядок ×","Грядки растут быстрее: ×").replace(" · Нужна защита: ",". Пригодится ").replace(" · Защита действует",". Твоя ферма под защитой")
        # The source provides event end in UTC without a year. Localize the
        # nearest date to the snapshot (including Dec 31 / Jan 1 rollover).
        import re
        m=re.search(r" · до (\d{2})-(\d{2}) (\d{2}):(\d{2}) UTC$",detail)
        if m:
            month,day,hour,minute=map(int,m.groups())
            candidates=[]
            for year in (captured.year-1,captured.year,captured.year+1):
                try:candidates.append(datetime(year,month,day,hour,minute,tzinfo=timezone.utc))
                except ValueError:pass
            if candidates:
                end=min(candidates,key=lambda d:abs((d-captured).total_seconds())).astimezone(timezone(timedelta(minutes=offset)))
                detail=detail[:m.start()]+f". До {end.strftime('%d.%m, %H:%M')} по твоему времени."
        if action=="Начнётся в ближайшие 2 часа":
            return f"{label}: событие скоро начнётся! {detail}".strip()
        if action=="Событие действует":
            return f"Сейчас на ферме: {label}. {detail}".strip()
    return f"{label}: {action}"+(f". {detail}" if detail else "")


def _notification_line(row,captured,offset):
    cat=row["category"]
    if cat=="telegram_quest":
        detail=row.get("detail")
        return "Загляни к Пампкин Питу в Telegram за ежедневным заданием."+(f"\n\n{detail}" if detail else "")
    if cat=="deliveries":
        gain=readable_amount(row["profit"],6)
        requirements=(row.get("requirements") or "")[:180]
        display=f"{row['label'][:100]}: ≈ +{gain} FLOWER прибыли" if not gain.startswith("меньше") else f"{row['label'][:100]}: прибыль {gain} FLOWER"
        return display+(f"\n    Понадобится: {requirements}" if requirements else "")
    if cat in prefs.ROUTINE_CATEGORIES:
        return _routine_line(row,captured,offset)
    label=row["label"][:100]
    raw_action=row["action"][:100]
    action=ACTION_COPY.get(raw_action,raw_action)
    # For easy harvests the heading already explains the action, no boilerplate.
    if cat in {"crops","fruit","greenhouse","mining","salt","honey","flowers"} and raw_action not in ("Пересадить",):
        action=""
    if cat=="animals" and raw_action=="Собрать продукцию":
        action="Можно собрать"
    q=row["quantity"]
    quantity_type=row["quantityType"]
    pieces=[]
    if action:pieces.append(action)
    caption=_count_caption(row)
    if caption:pieces.append(caption)
    if q is not None and quantity_type in ("exact","expected","base","charges","tiles"):
        qualifier={"expected":"≈ ","base":"базово: ","charges":"","tiles":"","exact":""}[quantity_type]
        if quantity_type=="charges":
            unit=" "+plural_count(int(q),("заряд","заряда","зарядов")).split(" ",1)[1] if q==int(q) else " заряда"
        elif quantity_type=="tiles":
            unit=" "+plural_count(int(q),("клетка","клетки","клеток")).split(" ",1)[1] if q==int(q) else " клетки"
        else:unit=" шт."
        pieces.append(qualifier+readable_amount(q)+unit)
    text=label+(": "+", ".join(pieces) if pieces else "")
    return text


def _uncertain_ready(row):
    # A short, natural qualifier, not a technical explanation. The amount
    # itself is still independently marked as exact or estimated.
    return bool(row.get("predicted") or (row.get("approx") and row["category"] not in prefs.ROUTINE_CATEGORIES and row["category"]!="deliveries"))


def notification_text(farm_id, rows, captured, offset, *, plain=False):
    """Short action-focused digest, with the same content in the plain fallback."""
    grouped=defaultdict(list)
    for row in rows:
        grouped[row["category"]].append(row)
    all_uncertain=bool(rows) and all(_uncertain_ready(r) for r in rows)
    single=len(grouped)==1
    escape=(lambda value:value) if plain else html.escape
    bold=(lambda value:value) if plain else (lambda value:"<b>"+value+"</b>")
    sections=[]
    for category,title in prefs.CATEGORIES.items():
        values=grouped.get(category)
        if not values:continue
        heading=HEADLINES.get(category,title) if single else title
        if category=="telegram_quest":
            sections.append((bold(escape(heading))+"\n",[escape(_notification_line(r,captured,offset)) for r in values]))
            continue
        # Petting is one action for every pet, including NFT pets. The
        # notification counts newly ready pets, while the actual event keys
        # (and deduplication) still keep the individual game objects.
        petting=[]
        if category=="pets":
            petting=[r for r in values if r["action"] in ("Погладить питомца","Можно погладить")]
            values=[r for r in values if r["action"] not in ("Погладить питомца","Можно погладить")]
        pet_lines=[]
        if petting:
            confirmed=sum(r["count"] for r in petting if not _uncertain_ready(r))
            estimated=sum(r["count"] for r in petting if _uncertain_ready(r))
            forms=("питомца","питомцев","питомцев")
            if confirmed:
                pet_lines.append("Пора погладить "+plural_count(confirmed,forms)+".")
            if estimated:
                pet_lines.append(("Проверь ещё " if confirmed else "Пора погладить ")+plural_count(estimated,forms)+".")
            if not values:
                heading="🐾 Питомцы ждут ласки!" if single else title
                sections.append((bold(escape(heading))+("\n" if single else ""),[escape(line) for line in pet_lines]))
                continue
        intro=""
        if single:
            if all_uncertain:
                intro=CHECK_INTRO.get(category,"Загляни на ферму:")
            elif any(_uncertain_ready(r) for r in values):
                intro="Загляни на ферму: есть дела, которыми можно заняться."
            else:
                intro=READY_INTRO.get(category,"")
            if category=="fruit" and any(r["action"]=="Пересадить" for r in values):
                intro="Загляни в сад и проверь растения:" if all_uncertain else "В саду есть растения, которым пора уделить внимание:"
        heading=bold(escape(heading))
        if intro:
            heading+="\n\n"+escape(intro)
        combined={}
        for item in values:
            key=(item["label"],item["action"],item.get("facility"),item["quantityType"],_uncertain_ready(item),item.get("requirements"),item.get("detail"))
            prev=combined.get(key)
            if prev:
                prev["count"]+=item["count"]
                prev["quantity"]=prev["quantity"]+item["quantity"] if prev["quantity"] is not None and item["quantity"] is not None else None
                if category=="deliveries":prev["profit"]+=item["profit"]
            else:combined[key]=dict(item)
        lines=["• "+escape(line) for line in pet_lines]
        for item in combined.values():
            prefix="Проверь: " if _uncertain_ready(item) and not all_uncertain else ""
            lines.append("• "+escape(prefix+_notification_line(item,captured,offset)))
        sections.append((heading,lines))
    text="" if single else bold("🌻 Пора заглянуть на ферму!" if all_uncertain else "🌻 На ферме появились новые дела!")
    truncated=False
    for heading,lines in sections:
        block=("\n\n" if text else "")+heading
        if len(text)+len(block)+1+len(lines[0])+75>3500:
            truncated=True;break
        text+=block
        for line in lines:
            if len(text)+1+len(line)+75>3500:
                truncated=True;break
            text+="\n"+line
        if truncated:break
    if truncated:text+="\n\n"+TRUNCATION_NOTICE
    return text


def notification_batches(farm_id, rows, captured, offset):
    """Split long digests before reservation. Every row appears in one batch;
    no truncation marker can consume events that were never shown."""
    order={name:i for i,name in enumerate(prefs.CATEGORIES)}
    rows=sorted(rows,key=lambda row:order.get(row["category"],len(order)))
    batch=[]
    for row in rows:
        candidate=batch+[row]
        rendered=notification_text(farm_id,candidate,captured,offset)
        if batch and rendered.endswith(TRUNCATION_NOTICE):
            yield batch
            batch=[row]
        else:
            batch=candidate
    if batch:
        yield batch


def notification_plain(farm_id, rows, captured, offset):
    """Same compact message after a definite HTML rejection."""
    return notification_text(farm_id, rows, captured, offset, plain=True)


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
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=8),trust_env=False) as session:
            async with session.get(url,params={"id":str(farm_id),"view":"profitable-deliveries"},allow_redirects=False) as response:
                if response.status!=200:return None
                raw=bytearray()
                async for chunk in response.content.iter_chunked(16384):
                    raw.extend(chunk)
                    if len(raw)>256*1024:return None
                return profitable_delivery_rows(json.loads(raw),captured)
    except (aiohttp.ClientError,asyncio.TimeoutError,ValueError):
        return None


async def fetch_pete_prices(farm_id,now):
    # This is our site's own read-only market valuation, not a call to SFL.
    host="astro-dev" if config.PILOT_RELEASE else "astro"
    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=8),trust_env=False) as session:
            async with session.get(f"http://{host}:4321/api/farm-profile.json",params={"id":str(farm_id),"view":"pete-reward-prices"},allow_redirects=False) as response:
                if response.status!=200:return {}
                raw=bytearray()
                async for chunk in response.content.iter_chunked(8192):
                    raw.extend(chunk)
                    if len(raw)>32768:return {}
                data=json.loads(raw)
                at=data.get("valuedAt")
                if data.get("status")!="ready" or not finite(at) or abs(at-now.timestamp()*1000)>300000 or not isinstance(data.get("prices"),dict):return {}
                return {k:v for k,v in data["prices"].items() if k in pete_quests.LABELS and finite(v) and v>=0}
    except (aiohttp.ClientError,asyncio.TimeoutError,ValueError,TypeError,AttributeError):
        return {}


def pete_quest_name(snapshot,captured):
    # The same per-farm quest timestamp that the existing readiness engine
    # already reads. Only a current quest can have an answer attached; never
    # infer which question from date or select an answer for the player.
    try:
        quest=snapshot["farm"]["telegram"]["quest"]
        start=quest.get("startAt")
        name=quest.get("name")
        if finite(start) and 0<start<=captured.timestamp()*1000 and pete_quests.find_quest(name):
            return name
    except (KeyError,AttributeError,TypeError):
        pass
    return None


def last_quiet_end(now,offset,start,end):
    if start is None or end is None or start==end:return None
    local=now.astimezone(timezone(timedelta(minutes=offset)))
    stop=local.replace(hour=end//60,minute=end%60,second=0,microsecond=0)
    if stop>local:stop-=timedelta(days=1)
    return stop.astimezone(timezone.utc)


async def run_projection(snapshot,captured,engine,field):
    # The engine is a pure local JS program. No shell, no internet, no credentials.
    data=json.dumps({"snapshot":snapshot,"now":int(captured.timestamp()*1000)},ensure_ascii=False).encode()+b"\n"
    if len(data)>16*1024*1024: raise ValueError("snapshot too large")
    proc=await asyncio.create_subprocess_exec("node",str(engine),stdin=asyncio.subprocess.PIPE,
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
    if not isinstance(result.get(field),list):
        raise ValueError("invalid readiness result")
    return result[field]



async def project(snapshot,captured):
    return await run_projection(snapshot,captured,ENGINE,"timers")


async def project_cached(farm_id,snapshot,captured):
    # A forecast revisits one snapshot without starting Node on each tick.
    # Bounded by number of active farms, never reused for a different capture.
    key=(farm_id,captured)
    hit=PROJECT_CACHE.get(key)
    if hit is None:
        hit=await project(snapshot,captured)
        PROJECT_CACHE[key]=hit
        while len(PROJECT_CACHE)>PROJECT_CACHE_MAX or sum(len(v) for v in PROJECT_CACHE.values())>PROJECT_CACHE_ROWS_MAX and len(PROJECT_CACHE)>1:PROJECT_CACHE.popitem(last=False)
    PROJECT_CACHE.move_to_end(key)
    return list(hit)


def routine_rows(rows,captured):
    result=[]
    captured_ms=int(captured.timestamp()*1000)
    for r in rows[:200]:
        if not isinstance(r,dict):continue
        cat,key,label,action,detail=(r.get(k) for k in ("category","key","label","action","detail"))
        at,until,count=(r.get(k) for k in ("at","validUntil","count"))
        if cat not in prefs.ROUTINE_CATEGORIES or not all(isinstance(v,str) and v for v in (key,label,action)) or not all(finite(v) for v in (at,until,count)):
            continue
        if not 0<=at<=captured_ms<until<=captured_ms+8*86400000 or not 1<=count<=10000:continue
        digest=hashlib.sha256(key.encode()).hexdigest()[:32]
        result.append({"group":"routine","routineCategory":cat,"routineKey":digest,"validUntil":int(until),"name":digest,"label":label[:100],"action":action[:100],"detail":detail[:220] if isinstance(detail,str) else None,"at":at,"count":int(count),"approx":False})
    return result


async def project_routine(snapshot,captured):
    return routine_rows(await run_projection(snapshot,captured,ROUTINE_ENGINE,"routine"),captured)


def preserve_routine_state(state,old,categories,now):
    now_ms=int(now.timestamp()*1000)
    for key,value in old.items():
        if not key.startswith('["routine",'):continue
        try:
            prefix,cat,digest,until=json.loads(key)
            if prefix=="routine" and cat in categories and finite(until) and now_ms<until and finite(value) and value>0:
                state.setdefault(key,1)
        except (ValueError,TypeError):
            continue
    return state


async def _delay(conn,row,at,requested=None,status=None):
    await conn.execute("""
        UPDATE goblin_farm_notifications SET next_check_at=$3,
          last_requested_at=COALESCE($4,last_requested_at),
          last_check_at=now(),last_check_status=COALESCE($5,last_check_status)
        WHERE telegram_id=$1 AND revision=$2
    """,row["telegram_id"],row["revision"],at,requested,status)


async def _reserve(conn,row,state,captured,next_check):
    # Persist before sending to prevent duplicate alerts after an ambiguous
    # Telegram timeout or process restart. Definitive rate-limit rejection is
    # rolled back below. User setting changes invalidate the reservation.
    return await conn.fetchval("""
        UPDATE goblin_farm_notifications SET notified=$3,last_snapshot_at=$4,next_check_at=$5,
          last_check_at=now(),last_check_status='processed'
        WHERE telegram_id=$1 AND revision=$2 AND enabled
        RETURNING telegram_id
    """,row["telegram_id"],row["revision"],state,captured,next_check)


async def _delivery_result(conn,row,status,categories,attempt=False):
    try:
        await conn.execute("""
            UPDATE goblin_farm_notifications SET
              last_delivery_attempt_at=CASE WHEN $5 THEN now() ELSE last_delivery_attempt_at END,
              last_delivery_at=CASE WHEN $3='sent' THEN now() ELSE last_delivery_at END,
              last_delivery_status=$3,last_delivery_categories=$4::text[]
            WHERE telegram_id=$1 AND revision=$2
        """,row["telegram_id"],row["revision"],status,categories,attempt)
    except Exception:
        log.warning("Notification diagnostic write failed",exc_info=False)


def pending_quiet_preview(row,now):
    window=prefs.next_quiet_window(now,row["utc_offset"],row["quiet_start"],row["quiet_end"])
    if not window or row.get("quiet_preview_at")==window[0] or not set(row["categories"]) & FORECAST_CATEGORIES:
        return None
    return window


def quiet_preview_check(row,now,next_check):
    window=pending_quiet_preview(row,now)
    if window:
        target=window[0]-QUIET_PREVIEW_LEAD
        if target>now:
            return min(next_check,target)
    return next_check


def quiet_preview_rows(timers,categories,start,end):
    """Current snapshot: only selected timed actions in the FIRST quiet hour."""
    lower=int(start.timestamp()*1000)
    upper=int(min(start+QUIET_PREVIEW_HORIZON,end).timestamp()*1000)
    end_ms=int(end.timestamp()*1000)
    grouped={}
    for t in timers:
        if not isinstance(t,dict) or t.get("confirmOnly"):
            continue
        category=classify(t)
        at,count=t.get("at"),t.get("count")
        if category not in categories & FORECAST_CATEGORIES or not finite(at) or not finite(count) or not 1<=count<=10000:
            continue
        if not lower<=at<=upper or at>=end_ms:
            continue
        label=str(t.get("label") or t.get("name") or "")[:100]
        name=str(t.get("name") or "")[:100]
        action=str(t.get("action") or "")[:100]
        facility=str(t.get("facility") or "")[:100]
        if not label:
            continue
        group=_collection_group(category,name,action,facility)
        previous=grouped.get(group)
        if previous:
            previous["count"]+=int(count)
            previous["first"]=min(previous["first"],int(at))
            previous["last"]=max(previous["last"],int(at))
        else:
            grouped[group]={"category":category,"name":name,"label":label,"action":action,"facility":facility,
                            "count":int(count),"first":int(at),"last":int(at)}
    return sorted(grouped.values(),key=lambda r:(r["first"],r["label"]))


def quiet_preview_text(rows,start,now,offset):
    tz=timezone(timedelta(minutes=offset))
    def clock(ms):return datetime.fromtimestamp(ms/1000,tz).strftime("%H:%M")
    def minutes(ms):return max(1,math.ceil((ms/1000-now.timestamp())/60))
    heading=f"🌙 <b>Скоро тихие часы!</b>\n\nПосле {start.astimezone(tz).strftime('%H:%M')} на ферме ожидаются:"
    lines=[]
    for r in rows[:12]:
        caption=_count_caption(r)
        label=r["label"]
        if r["category"]=="pets" and r["action"] in ("Погладить питомца","Можно погладить"):
            label="Питомцы";caption=plural_count(r["count"],("питомец","питомца","питомцев"))
        action=ACTION_COPY.get(r["action"],r["action"])
        if r["category"] in {"crops","fruit","greenhouse","mining","salt","honey","flowers"} and r["action"]!="Пересадить":
            action=""
        fields=[caption,action]
        first,last=r["first"],r["last"]
        when=clock(first) if clock(first)==clock(last) else clock(first)+"–"+clock(last)
        wait=str(minutes(first)) if minutes(first)==minutes(last) else str(minutes(first))+"–"+str(minutes(last))
        detail=", ".join(v for v in fields if v)
        line="• "+html.escape(label+((": "+detail) if detail else "")+f" в {when} (через {wait} мин)")
        if len(heading)+sum(len(x)+1 for x in lines)+len(line)+200>3500:
            break
        lines.append(line)
    if len(rows)>len(lines):
        lines.append(f"• Ещё {len(rows)-len(lines)} дел")
    return heading+"\n"+"\n".join(lines)+"\n\nЕсли не хочется оставлять их до утра, можно немного подождать."


async def send_quiet_preview(conn,bot,row,rows,start,now):
    # Separate reservation: a preview must NOT mark the coming harvest sent.
    if not await conn.fetchval("""
        UPDATE goblin_farm_notifications SET quiet_preview_at=$3
        WHERE telegram_id=$1 AND revision=$2 AND enabled
          AND quiet_preview_at IS DISTINCT FROM $3
        RETURNING telegram_id
    """,row["telegram_id"],row["revision"],start):
        return None
    categories=sorted({r["category"] for r in rows})
    await _delivery_result(conn,row,"pending",categories,attempt=True)
    status="sent";retry=None
    try:
        # Escape all dynamic labels; the preview has a bounded number of lines.
        text=quiet_preview_text(rows,start,now,row["utc_offset"])
        await bot.send_message(row["telegram_id"],text,disable_web_page_preview=True)
    except TelegramRetryAfter as exc:
        status="retry";retry=now+timedelta(seconds=max(POLL_SEC,exc.retry_after))
    except TelegramForbiddenError:
        status="forbidden"
    except TelegramBadRequest:
        status="rejected";retry=now+timedelta(seconds=60)
    except Exception:
        status="uncertain"
        log.warning("Quiet preview delivery uncertain; reservation preserved",exc_info=False)
    await _delivery_result(conn,row,status,categories)
    if status=="forbidden":
        await conn.execute("UPDATE goblin_farm_notifications SET enabled=false,revision=revision+1 WHERE telegram_id=$1 AND revision=$2",row["telegram_id"],row["revision"])
        return start
    if retry is not None:
        await conn.execute("""
            UPDATE goblin_farm_notifications SET quiet_preview_at=$3
            WHERE telegram_id=$1 AND revision=$2 AND quiet_preview_at=$4
        """,row["telegram_id"],row["revision"],row.get("quiet_preview_at"),start)
        return min(retry,start)
    return None


class Admission:
    """One bounded admission budget for all due subscribers in a worker pass."""
    def __init__(self,queue_count):
        self.remaining=SCALED_REQUESTS_PER_PASS
        self.queue_count=queue_count
        self.lock=asyncio.Lock()

    async def enqueue(self,conn,farm_id,priority):
        async with self.lock:
            if self.remaining<=0 or self.queue_count>=SCALED_QUEUE_MAX:
                # Promote an existing request without duplicating it or
                # shortening the worker's retry/lease. No admission slot used.
                result=await conn.execute("UPDATE farm_refresh_queue SET priority=GREATEST(priority,$2) WHERE farm_id=$1",farm_id,priority)
                return result=="UPDATE 1"
            inserted=await conn.fetchval("""
                INSERT INTO farm_refresh_queue(farm_id,priority) VALUES($1,$2)
                ON CONFLICT(farm_id) DO NOTHING RETURNING farm_id
            """,farm_id,priority)
            if inserted is not None:
                self.remaining-=1;self.queue_count+=1
                return True
            return (await conn.execute("UPDATE farm_refresh_queue SET priority=GREATEST(priority,$2) WHERE farm_id=$1",farm_id,priority))=="UPDATE 1"


def farm_activity_fingerprint(snapshot,timers):
    farm=snapshot.get("farm",{}) if isinstance(snapshot,dict) else {}
    activity=farm.get("farmActivity") if isinstance(farm,dict) else None
    # Stable due times + game counters are activity hints only. In legacy
    # batch responses actual game-save updatedAt is not available.
    compact=sorted((str(t.get("group")),str(t.get("name")),str(t.get("facility")),str(t.get("action")),
                    str(t.get("at")),str(t.get("count"))) for t in timers if isinstance(t,dict))
    return hashlib.sha256(json.dumps([activity,compact],sort_keys=True,ensure_ascii=False,separators=(",",":"),default=str).encode()).hexdigest()


def scaled_refresh_policy(row,timers,captured,now,selected,signature=None,queue_pressure=0):
    """Old snapshots only schedule requests: never authorize stale notices."""
    cutoff=int((now+FAST_REFRESH).timestamp()*1000)
    current=int(now.timestamp()*1000)
    old=row["notified"] or {}
    due,nearest=get_events(timers,selected,captured,now,now)
    # Any newly ready object, or nearby known timer, warrants priority.
    # An already-announced unchanged ready object does not keep a farm hot.
    urgent=any(v["count"]>old.get(k,0) if finite(old.get(k,0)) else True for k,v in due.items())
    captured_ms=int(captured.timestamp()*1000)
    urgent=urgent or any(isinstance(t,dict) and classify(t) in selected & (FORECAST_CATEGORIES|{"telegram_quest"}) and
                        finite(t.get("at")) and (current<t["at"]<=cutoff or
                        (t.get("confirmOnly") and captured_ms<t["at"]<=current)) for t in timers)
    recently_changed=row.get("farm_activity_seen_at")
    if signature and signature!=row.get("farm_activity_hash"):
        recently_changed=captured
    if urgent:
        return FAST_REFRESH,2,nearest
    # Under pressure defer only non-urgent discovery, not near-ready work.
    active_interval=timedelta(minutes=7 if queue_pressure>=40 else 5)
    idle_interval=timedelta(minutes=15 if queue_pressure>=40 else 10)
    if queue_pressure>=120:
        active_interval=timedelta(minutes=10);idle_interval=timedelta(minutes=20)
    if recently_changed and now-recently_changed<=SCALED_IDLE:
        return active_interval,1,nearest
    return idle_interval,0,nearest


async def handle_row(conn,bot,row,now,request_budget):
    if not config.farm_feature_allowed(row["farm_id"],row["telegram_id"]):
        return 0
    start_mono=time.monotonic()
    quiet=prefs.quiet_until(now,row["utc_offset"],row["quiet_start"],row["quiet_end"])
    if quiet or not row["categories"]:
        await _delay(conn,row,quiet or now+DISCOVER,status="quiet" if quiet else "no_categories")
        return 0
    captured=row["captured_at"]
    scaled=isinstance(request_budget,Admission)
    fast=bool(config.PILOT_RELEASE and row.get("fast_mode",False))
    quiet_end=last_quiet_end(now,row["utc_offset"],row["quiet_start"],row["quiet_end"])
    before_quiet_end=bool(captured and quiet_end and captured<quiet_end)
    last=row["last_requested_at"]
    valid=bool(captured and live_snapshot(row["data"],captured) and captured<=now+timedelta(seconds=30) and not before_quiet_end)
    boundary=valid and weather_boundary_crossed(row["data"],captured,now)
    fresh=valid and not boundary and now-captured<=FRESH
    is_new=fresh and (row["last_snapshot_at"] is None or captured>row["last_snapshot_at"])
    selected=set(row["categories"])
    preview=pending_quiet_preview(row,now)
    preview_open=bool(preview and preview[0]-QUIET_PREVIEW_LEAD<=now<preview[0])
    hint=bool(scaled and fast and valid and not boundary and now-captured<=SCALED_HINT_MAX)
    timers=await project_cached(row["farm_id"],row["data"],captured) if (fresh and (fast or is_new or preview_open)) or hint else None
    # Active-window refresh is adaptive: the fast pilot's two-minute floor is
    # only used if a selected timer is ready or approaches within two minutes.
    # Otherwise fall back to normal five-minute discovery. No constant
    # two-minute polling of sleeping/no-op farms.
    soon_ms=int((now+FAST_REFRESH).timestamp()*1000)
    active=bool(timers and any(isinstance(t,dict) and classify(t) in selected & (FORECAST_CATEGORIES|{"telegram_quest"}) and finite(t.get("at")) and 0<=t["at"]<=soon_ms for t in timers))
    interval=FAST_REFRESH if fast and (active or not fresh) else RETRY_REQUEST
    priority=2 if active else 1
    planned_nearest=None
    if scaled and hint and timers is not None:
        signature=farm_activity_fingerprint(row["data"],timers)
        interval,priority,planned_nearest=scaled_refresh_policy(row,timers,captured,now,selected,signature,request_budget.queue_count)
        if fresh and signature!=row.get("farm_activity_hash"):
            await conn.execute("""
                UPDATE goblin_farm_notifications SET farm_activity_hash=$3,farm_activity_seen_at=$4
                WHERE telegram_id=$1 AND revision=$2
            """,row["telegram_id"],row["revision"],signature,captured)
    if scaled and preview_open:
        interval=min(interval,RETRY_REQUEST);priority=max(2,priority)
    should_request=not valid or boundary or now-captured>=interval
    requested=0
    # The pilot uses the SAME shared collector queue and global SFL limiter.
    # A two-minute floor per opted-in farm and queue pressure check prevent
    # starvation. No direct game/API polling and no public cooldown change.
    if scaled and should_request and priority>=2 and last is not None and now-last<interval:
        await conn.execute("UPDATE farm_refresh_queue SET priority=GREATEST(priority,2) WHERE farm_id=$1",row["farm_id"])
    if should_request and (last is None or now-last>=interval):
        accepted=False
        if scaled:
            accepted=await request_budget.enqueue(conn,row["farm_id"],max(priority,2 if not valid or boundary else 0))
        elif request_budget>0:
            count=await conn.fetchval("SELECT count(*) FROM farm_refresh_queue")
            if count<MAX_QUEUE:
                await conn.execute("INSERT INTO farm_refresh_queue(farm_id) VALUES($1) ON CONFLICT(farm_id) DO NOTHING",row["farm_id"])
                accepted=True
        if accepted:
            await _delay(conn,row,quiet_preview_check(row,now,now+timedelta(seconds=POLL_SEC*2)),now,status="awaiting_snapshot")
            requested=1
    if fresh and preview_open and timers is not None:
        wall=now+timedelta(seconds=time.monotonic()-start_mono)
        if wall+timedelta(seconds=POLL_SEC)<preview[0] and wall-captured<=FRESH:
            upcoming=quiet_preview_rows(timers,selected,*preview)
            if upcoming:
                retry=await send_quiet_preview(conn,bot,row,upcoming,preview[0],wall)
                if retry is not None:
                    await _delay(conn,row,retry,status="waiting_new_snapshot")
                    return requested
    if not fresh or (not fast and not is_new):
        if not requested:
            wait=now+timedelta(seconds=POLL_SEC*2) if should_request else max(now+timedelta(seconds=POLL_SEC),captured+interval)
            if scaled and planned_nearest is not None:
                target=datetime.fromtimestamp(planned_nearest/1000,timezone.utc)-FAST_REFRESH
                wait=min(wait,max(now+timedelta(seconds=POLL_SEC),target))
            await _delay(conn,row,quiet_preview_check(row,now,wait),status="awaiting_snapshot" if not fresh else "waiting_new_snapshot")
        return requested
    # Reevaluate the last authoritative future timers exactly when they mature;
    # all such alerts are explicitly labelled as forecasts. Never extrapolate
    # after a 5-minute-old snapshot or invent another harvest after collection.
    delivery_unknown="deliveries" in row["categories"]
    if delivery_unknown and is_new:
        delivery_rows=await fetch_profitable_deliveries(row["farm_id"],captured)
        if delivery_rows is not None:
            delivery_unknown=False
            timers+=delivery_rows
    if is_new and selected & prefs.ROUTINE_CATEGORIES:
        try:timers+=await project_routine(row["data"],captured)
        except Exception:log.warning("Optional routine projection unavailable",exc_info=False)
    events,nearest=get_events(timers,selected,captured,now if fast else None,now)
    old_state=row["notified"] or {}
    deferred=defer_close_collections(timers,events,old_state,selected,now) if fast else set()
    new,state=new_events({key:value for key,value in events.items() if key not in deferred},old_state)
    # Deferred rows were not sent. Retain only their already-announced counts
    # (if any), so a fresh snapshot or restart cannot lose the pending notice.
    for key in deferred:
        old=old_state.get(key,0)
        if finite(old) and old>0:state[key]=min(int(old),events[key]["count"])
    preserve_routine_state(state,old_state,selected,now)
    if delivery_unknown:
        # A temporary pricing failure is not proof that previously announced
        # deliveries disappeared. Preserve their deduplication state.
        state.update({key:value for key,value in (row["notified"] or {}).items() if key.startswith('["deliveries",')})
    earliest=max(now+timedelta(seconds=POLL_SEC),captured+interval)
    next_check=now+timedelta(seconds=POLL_SEC*2) if should_request else earliest
    if nearest is not None and fast:
        due=datetime.fromtimestamp(nearest/1000,timezone.utc)
        next_check=min(next_check,max(now+timedelta(seconds=POLL_SEC),due))
        if scaled and due-now>FAST_REFRESH:
            next_check=min(next_check,due-FAST_REFRESH)
    # Known old timers are hints only; a fresh snapshot is still mandatory.
    next_check=quiet_preview_check(row,now,min(next_check,now+(interval if scaled else DISCOVER)))
    stop=prefs.quiet_until(now+timedelta(seconds=time.monotonic()-start_mono),row["utc_offset"],row["quiet_start"],row["quiet_end"])
    if stop:
        await _delay(conn,row,stop,status="quiet")
        return requested
    if any(r["category"]=="telegram_quest" for r in new):
        name=pete_quest_name(row["data"],captured)
        if name:
            prices=await fetch_pete_prices(row["farm_id"],now)
            detail=pete_quests.describe(name,prices)
            for event in new:
                if event["category"]=="telegram_quest":event["detail"]=detail
    if not new:
        await _reserve(conn,row,state,captured,next_check)
        return requested
    # Reserve only the rows actually present in each outgoing message. Unsent
    # batches keep their earlier counts and are retried on the next pass,
    # including strict mode (last_snapshot_at advances only after the final batch).
    batches=list(notification_batches(row["farm_id"],new,captured,row["utc_offset"]))
    committed=dict(state)
    for event in new:
        key=event["eventKey"]
        old=old_state.get(key,0)
        if finite(old) and old>0:committed[key]=min(int(old),state[key])
        else:committed.pop(key,None)
    previous_snapshot=row["last_snapshot_at"]
    retry_at=now+timedelta(seconds=POLL_SEC)
    for index,batch in enumerate(batches[:MAX_BATCHES_PER_PASS]):
        quiet=prefs.quiet_until(now+timedelta(seconds=time.monotonic()-start_mono),row["utc_offset"],row["quiet_start"],row["quiet_end"])
        if quiet:
            await _delay(conn,row,quiet,status="quiet")
            return requested
        pending=index+1<len(batches)
        reserved={**committed,**{event["eventKey"]:state[event["eventKey"]] for event in batch}}
        last_checked=previous_snapshot if pending else captured
        if not await _reserve(conn,row,reserved,last_checked,retry_at if pending else next_check):
            return requested
        # The worker may stop after reservation; record the attempt separately.
        # The private diagnostic never includes message content or Telegram IDs.
        categories=sorted({event["category"] for event in batch})
        await _delivery_result(conn,row,"pending",categories,attempt=True)
        status="sent"
        definite_retry=None
        try:
            await bot.send_message(row["telegram_id"],notification_text(row["farm_id"],batch,captured,row["utc_offset"]),
                disable_web_page_preview=True)
        except TelegramRetryAfter as exc:
            status="retry";definite_retry=max(POLL_SEC,exc.retry_after)
        except TelegramForbiddenError:
            status="forbidden"
        except TelegramBadRequest:
            log.warning("Farm readiness HTML message rejected; trying compact plain-text summary")
            try:
                await bot.send_message(row["telegram_id"],notification_plain(row["farm_id"],batch,captured,row["utc_offset"]),
                    parse_mode=None,disable_web_page_preview=True)
            except TelegramRetryAfter as exc:
                status="retry";definite_retry=max(POLL_SEC,exc.retry_after)
            except TelegramForbiddenError:
                status="forbidden"
            except TelegramBadRequest:
                # A definite rejection did not deliver this batch. Do not lose it.
                status="rejected";definite_retry=60
            except Exception:
                status="uncertain"
                log.warning("Farm readiness fallback delivery unsuccessful",exc_info=False)
        except Exception:
            status="uncertain"
            log.warning("Farm readiness delivery uncertain; state reserved",exc_info=True)
        await _delivery_result(conn,row,status,categories)
        if definite_retry is not None:
            # Keep successful earlier batches, but retry the rejected and all
            # later ones. Leave last_snapshot_at unchanged for strict mode.
            await _reserve(conn,row,committed,previous_snapshot,now+timedelta(seconds=definite_retry))
            return requested
        if status=="forbidden":
            await conn.execute("UPDATE goblin_farm_notifications SET enabled=false,revision=revision+1 WHERE telegram_id=$1 AND revision=$2",row["telegram_id"],row["revision"])
            return requested
        committed=reserved
        # Uncertain outcome may already have reached Telegram; avoid duplicating
        # it blindly, but other unattempted batches are still eligible.

    return requested


async def run_once(bot):
    pool=await db.get_pool()
    async with pool.acquire() as conn:
        if not await conn.fetchval("SELECT pg_try_advisory_lock($1)",LOCK):
            return
        try:
            scaled=config.SFL_SCALED_NOTIFICATIONS and config.SFL_SHARED_API_BUDGET
            limit=SCALED_SUBSCRIBERS if scaled else MAX_SUBSCRIBERS
            rows=await conn.fetch("""
                SELECT n.*,f.farm_id,c.data,c.updated_at AS captured_at
                FROM goblin_farm_notifications n
                JOIN farmers f USING (telegram_id)
                LEFT JOIN farm_cache c ON c.farm_id=f.farm_id
                WHERE n.enabled AND n.next_check_at<=now()
                  AND ($2::boolean OR (f.farm_id=ANY($3::bigint[]) AND f.telegram_id=ANY($4::bigint[])))
                ORDER BY n.next_check_at,n.telegram_id LIMIT $1
            """,limit,config.FARM_FEATURE_PUBLIC,list(config.FARM_FEATURE_TEST_IDS),list(config.ADMIN_TELEGRAM_IDS))
            if scaled:
                budget=Admission(await conn.fetchval("SELECT count(*) FROM farm_refresh_queue"))
                semaphore=asyncio.Semaphore(SCALED_CONCURRENCY)
                async def process(row):
                    async with semaphore, pool.acquire() as worker:
                        now=datetime.now(timezone.utc)
                        try:
                            await handle_row(worker,bot,row,now,budget)
                        except Exception:
                            log.warning("Farm readiness check failed",exc_info=True)
                            await _delay(worker,row,now+timedelta(seconds=30),status="error")
                await asyncio.gather(*(process(row) for row in rows))
            else:
                budget=MAX_REQUESTS_PER_PASS
                for row in rows:
                    now=datetime.now(timezone.utc)
                    try:
                        budget-=await handle_row(conn,bot,row,now,budget)
                    except Exception:
                        log.warning("Farm readiness check failed",exc_info=True)
                        await _delay(conn,row,now+timedelta(seconds=30),status="error")
            return len(rows)>=limit
        finally:
            await conn.execute("SELECT pg_advisory_unlock($1)",LOCK)


async def run_loop(bot):
    if not config.FARM_NOTIFICATIONS_ENABLED:
        return
    while True:
        busy=False
        try:
            busy=await run_once(bot)
        except Exception:
            log.warning("Farm readiness loop failed",exc_info=True)
        await asyncio.sleep(5 if config.SFL_SCALED_NOTIFICATIONS and config.SFL_SHARED_API_BUDGET and busy else POLL_SEC)
