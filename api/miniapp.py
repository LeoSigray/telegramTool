"""
api/miniapp.py — Mini App «Клиент в один клик» поверх сервиса рассылок.

Покупатель открывает Mini App в Telegram, получает 10 сообщений в подарок, присылает
свой канал (сервис сам читает его и пишет текст), и дальше каждое нажатие большой
кнопки отправляет одно сообщение. Ответы и отправленные сообщения он видит в «Чатах»,
отвечает людям, правит и удаляет свои сообщения, пополняет баланс (Telegram Stars).
Всё «внутреннее» — аккаунты, лимиты, стоп-лист, база контактов — остаётся на стороне
сервиса и покупателю не показывается.

Маршруты (наружу через nginx открыт только префикс /miniapp/):
  GET  /miniapp/                       страница приложения (без авторизации)
  *    /miniapp/api/*                  API, авторизация — подпись Telegram initData
  POST /miniapp/bot/webhook            вебхук бота (секрет в заголовке)

Баланс: нажатие списывает 1 сообщение сразу, а если отправить не вышло, оно возвращается.
Очередь нажатий хранится в базе и переживает перезапуск сервиса (api/miniapp_send.py).
"""
import asyncio
import json
import logging
import os
import re
import secrets
import time
from datetime import datetime, timedelta, timezone
from typing import Literal
from urllib.parse import urlsplit

from fastapi import APIRouter, Depends, Header, HTTPException, Request, Response
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel, Field

from data import analytics as an
from data import miniapp_store as store
from . import miniapp_bot as bot
from . import miniapp_channel as channel
from . import miniapp_crypto as crypto
from . import miniapp_yookassa as yookassa
from . import miniapp_parse as finder
from . import miniapp_send as sender
from .miniapp_features import free_mode, messenger_enabled, search_flow
from .inbox_service import EDIT_WINDOW_HOURS, InboxError, delete_message, edit_message, hydrate, send_reply

log = logging.getLogger(__name__)
payment_log = logging.getLogger("uvicorn.error.payments")

router = APIRouter(prefix="/miniapp", tags=["miniapp"])
router.include_router(yookassa.router)

GIFT_MESSAGES = int(os.getenv("MINIAPP_GIFT", "10") or 10)
MAX_PENDING_TAPS = 10      # сколько нажатий может ждать у одного покупателя (каждое — поиск человека)
MIN_TEXT_LEN = 10
NOTIFY_INTERVAL_SEC = 15
APP_OPEN_GRACE_SEC = 20        # приложение опрашивает сервер каждые 2–5 с, пока открыто и на экране
_seen: dict[int, float] = {}   # когда покупатель последний раз обращался из приложения


def app_is_open(tg_id: int) -> bool:
    """Приложение открыто сейчас: бот не дублирует то, что человек и так видит в нём."""
    return time.time() - _seen.get(int(tg_id), 0.0) < APP_OPEN_GRACE_SEC

# Public tariffs: 4 rubles per message. Stars and USDT use the previous pricing ratios.
# MINIAPP_PACKS can override the native catalog.
DEFAULT_PACKS = [
    {"id": "p100", "messages": 100, "stars": 240, "usdt": 4.83},
    {"id": "p200", "messages": 200, "stars": 480, "usdt": 9.65},
    {"id": "p500", "messages": 500, "stars": 1200, "usdt": 24.13},
]
METHODS = [
    {"id": "stars", "title": "Telegram Stars", "available": True},
    {"id": "card", "title": "Банковская карта", "available": False, "hidden": True},
    {"id": "crypto", "title": "Криптовалюта", "available": False},
    {"id": "sbp", "title": "СБП", "available": False, "hidden": True},
]


def visible_methods() -> list[dict]:
    """Способы оплаты для покупателя. Спрятанные (card, sbp) возвращает MINIAPP_SHOW_METHODS=card,sbp."""
    show = {x.strip() for x in os.getenv("MINIAPP_SHOW_METHODS", "").split(",") if x.strip()}
    out = [{k: v for k, v in m.items() if k != "hidden"} for m in METHODS if not m.get("hidden") or m["id"] in show]
    for m in out:
        if m["id"] == "crypto":
            m["available"] = crypto.enabled()          # без адреса кошелька «Скоро»
            m["title"] = "Криптовалюта (USDT)" if crypto.enabled() else m["title"]
    return out


def packs() -> list[dict]:
    raw = os.getenv("MINIAPP_PACKS", "").strip()
    if raw:
        try:
            data = json.loads(raw)
            if isinstance(data, list) and data:
                return data
        except json.JSONDecodeError:
            log.warning("[miniapp] MINIAPP_PACKS — не JSON, беру пакеты по умолчанию")
    return DEFAULT_PACKS


# A stable Telegram ID keeps this private even if the username changes.
TEST_PACK_USER_ID = 902585472
TEST_PACK = {"id": "owner_test3", "messages": 3, "stars": 1, "usdt": 0.01, "badge": "Тест"}


def packs_for_user(user: dict) -> list[dict]:
    public = [p for p in packs() if p.get("id") != TEST_PACK["id"]]
    if user.get("tg_id") == TEST_PACK_USER_ID:
        return [*public, dict(TEST_PACK)]
    return public


# ──────────────────────────────────────────────────────────────────────────
#  Авторизация
# ──────────────────────────────────────────────────────────────────────────

def current_user(x_telegram_init_data: str = Header(default="")) -> dict:
    try:
        data = bot.validate_init_data(x_telegram_init_data)
    except bot.InitDataError as e:
        raise HTTPException(status_code=401, detail=str(e))
    u = data["user"]
    _seen[int(u["id"])] = time.time()
    return store.upsert_user(int(u["id"]), username=u.get("username"),
                             first_name=u.get("first_name"), last_name=u.get("last_name"))


# ──────────────────────────────────────────────────────────────────────────
#  Страница
# ──────────────────────────────────────────────────────────────────────────

@router.get("/", include_in_schema=False)
def page() -> FileResponse:
    path = os.path.join(os.path.dirname(__file__), "miniapp.html")
    return FileResponse(path, media_type="text/html", headers={"Cache-Control": "no-cache"})


# Шрифт Inter лежит рядом с приложением: свой шрифт одинаково рисует цифры на любом устройстве.
_STATIC_DIR = os.path.join(os.path.dirname(__file__), "static")
_STATIC_FILES = {"inter-cyrillic.woff2": "font/woff2", "inter-latin.woff2": "font/woff2",
                 "miniapp-search.js": "application/javascript",
                 "attempt-terms-v1.html": "text/html"}


@router.get("/static/{name}", include_in_schema=False)
def static_file(name: str) -> FileResponse:
    ctype = _STATIC_FILES.get(name)
    if ctype is None:
        raise HTTPException(status_code=404, detail="Не найдено")
    return FileResponse(os.path.join(_STATIC_DIR, name), media_type=ctype,
                        headers={"Cache-Control": "no-cache" if name.endswith(".js") else
                                 "public, max-age=31536000, immutable"})


# ──────────────────────────────────────────────────────────────────────────
#  API
# ──────────────────────────────────────────────────────────────────────────

def _leads_view(user: dict) -> dict:
    """Поиск человека умным парсингом: идёт ли он сейчас и почему не ушло последнее нажатие."""
    fail = store.last_failed_tap(user["tg_id"])
    return {"searching": (user.get("parse_status") or "") == "running",
            "last_fail": {"id": fail["id"], "error": fail["error"], "refunded": bool(fail["balance_debit"])}
            if fail else None}


def _channel_view(user: dict | None) -> dict | None:
    if not user or not user.get("channel"):
        return None
    return {"handle": user["channel"], "kind": user.get("channel_kind") or "channel",
            "status": user.get("channel_status") or "building", "description": user.get("channel_brief") or "",
            "text": user.get("offer_text") or "", "error": user.get("channel_error")}


def _demo_online(timestamp: float) -> int:
    # Общая кривая по Москве: не зависит от устройства, пользователя и реальных сессий.
    msk = datetime.fromtimestamp(timestamp, timezone(timedelta(hours=3)))
    minute = msk.hour * 60 + msk.minute
    points = ((0, 124), (5*60, 100), (9*60, 147), (12*60, 181),
              (15*60, 200), (18*60, 188), (21*60, 154), (24*60, 124))
    for (start, low), (end, high) in zip(points, points[1:]):
        if start <= minute < end:
            return round(low + (high - low) * (minute - start) / (end - start))
    return points[-1][1]


@router.get("/api/me")
def me(user: dict = Depends(current_user)) -> dict:
    tg = user["tg_id"]
    now = time.time()
    cutoff = now - APP_OPEN_GRACE_SEC
    return {
        "user": {"id": tg, "first_name": user["first_name"], "username": user["username"]},
        "balance": user["balance"],
        "gift": {"amount": GIFT_MESSAGES, "claimed": bool(user["gift_claimed"])},
        "lang": user.get("lang") if user.get("lang") in bot.LANGS else None,
        "channel": _channel_view(user),
        "leads": _leads_view(user),
        "pending": store.pending_taps(tg),
        "transit": store.transit(tg),
        "sent": store.sent_total(tg),
        "messenger_enabled": messenger_enabled(),
        "unread": store.unread_total(tg) if messenger_enabled() else 0,
        "support_unread": store.support_unread(tg),
        **({"operator": True, "ops_unread": store.ops_unread_threads()} if _is_operator(user) else {}),
        "has_paid": store.has_paid(tg),
        **({"search_flow": {"balance": store.paid_messages(tg), "free": free_mode(),
                            "goal": store.get_search_goal(tg),
                            "online": sum(last >= cutoff for last in tuple(_seen.values())),
                            "demo_online": _demo_online(now),
                            "group_defaults": finder.group_defaults(user) if user.get("channel") else {}}}
           if search_flow() else {}),
    }


@router.post("/api/gift")
def claim_gift(user: dict = Depends(current_user)) -> dict:
    if search_flow():
        raise HTTPException(status_code=404, detail="Не найдено")
    claimed = store.claim_gift(user["tg_id"], GIFT_MESSAGES)
    fresh = store.get_user(user["tg_id"])
    return {"claimed": claimed, "balance": fresh["balance"]}


class LangIn(BaseModel):
    lang: str = Field(pattern="^(ru|en)$")


@router.post("/api/lang")
def set_lang(body: LangIn, user: dict = Depends(current_user)) -> dict:
    """Язык интерфейса: покупатель выбирает его при первом входе и может сменить в профиле."""
    store.set_lang(user["tg_id"], body.lang)
    return {"lang": body.lang}


class ChannelIn(BaseModel):
    channel: str = Field(min_length=1, max_length=400)
    kind: str | None = Field(default=None, pattern="^(channel|topic)$")
    description: str = Field(default="", max_length=300)


class TextIn(BaseModel):
    text: str = Field(min_length=1, max_length=1000)


@router.get("/api/channel")
def get_channel(user: dict = Depends(current_user)) -> dict:
    return {"channel": _channel_view(store.get_user(user["tg_id"]))}


@router.post("/api/channel")
async def set_channel(body: ChannelIn, user: dict = Depends(current_user)) -> dict:
    """Покупатель говорит, что продвигает (канал, продукт или нишу); сервис в фоне пишет текст (building → ready)."""
    try:
        if body.kind == "channel":
            channel.start_build(user["tg_id"], channel.normalize(body.channel), kind="channel",
                                brief=body.description.strip())
        elif body.kind == "topic":
            topic = " ".join(body.channel.split())
            if len(topic) < channel.MIN_TOPIC_LEN:
                raise channel.ChannelError("Опишите продукт или нишу подробнее")
            channel.start_build(user["tg_id"], topic[:channel.MAX_TOPIC_LEN], kind="topic")
        else:
            channel.start_build(user["tg_id"], body.channel)
    except channel.ChannelError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return {"channel": _channel_view(store.get_user(user["tg_id"]))}


@router.put("/api/channel/text")
def set_text(body: TextIn, user: dict = Depends(current_user)) -> dict:
    """Покупатель поправил текст, который написала нейронка."""
    tg = user["tg_id"]
    if (store.get_user(tg) or {}).get("channel_status") != "ready":
        raise HTTPException(status_code=409, detail="Сначала подключите канал")
    text = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", "", body.text).strip()
    if len(text) < MIN_TEXT_LEN:
        raise HTTPException(status_code=400, detail=f"Напишите сообщение подлиннее (от {MIN_TEXT_LEN} символов)")
    store.set_offer_text(tg, text)
    return {"channel": _channel_view(store.get_user(tg))}


@router.post("/api/tap")
async def tap(user: dict = Depends(current_user)) -> dict:
    """Одно нажатие большой кнопки: списываем 1 сообщение и ставим его в очередь отправки."""
    if search_flow():
        raise HTTPException(status_code=404, detail="Не найдено")
    tg = user["tg_id"]
    fresh = store.get_user(tg) or {}
    if fresh.get("channel_status") != "ready" or not (fresh.get("offer_text") or "").strip():
        raise HTTPException(status_code=409, detail="Сначала подключите канал")
    if store.pending_taps(tg) >= MAX_PENDING_TAPS:
        raise HTTPException(status_code=429, detail="Подождите: предыдущие сообщения ещё отправляются")
    if not store.reserve(tg, 1):
        return JSONResponse(status_code=402, content={
            "detail": "Сообщения закончились. Пополните баланс.", "balance": 0})
    store.ensure_stream(tg)
    store.enqueue_tap(tg)
    return {"balance": store.get_user(tg)["balance"], "pending": store.pending_taps(tg),
            "sent": store.sent_total(tg)}


@router.post("/api/taps/{tap_id}/cancel")
def cancel_tap(tap_id: int, user: dict = Depends(current_user)) -> dict:
    """Покупатель забирает ожидающее сообщение назад: попытка возвращается на баланс."""
    tg = user["tg_id"]
    if not store.cancel_tap(tap_id, tg):
        raise HTTPException(status_code=409, detail="Это сообщение уже отправляется — отменить нельзя")
    fresh = store.get_user(tg) or {}
    return {"balance": fresh.get("balance", 0), "pending": store.pending_taps(tg),
            "transit": store.transit(tg)}


class BatchIn(BaseModel):
    count: int = Field(ge=1, le=200)


@router.post("/api/tap/batch")
async def tap_batch(body: BatchIn, user: dict = Depends(current_user)):
    """Рассылка одним жестом: ставим в очередь сразу несколько сообщений.

    Приложение можно закрыть — очередь живёт на сервере, воркер отправляет по мере того,
    как находятся люди и освобождаются аккаунты. Покупатель вернётся и увидит результат.
    """
    if search_flow():
        raise HTTPException(status_code=404, detail="Не найдено")
    tg = user["tg_id"]
    fresh = store.get_user(tg) or {}
    if fresh.get("channel_status") != "ready" or not (fresh.get("offer_text") or "").strip():
        raise HTTPException(status_code=409, detail="Сначала подключите канал")
    # Берём сколько есть: просить «ровно 50», когда на балансе 7, незачем —
    # покупатель жестом сказал «отправляй всё», а не «отправь ровно столько».
    want = min(body.count, int(fresh.get("balance") or 0))
    if want <= 0:
        return JSONResponse(status_code=402, content={
            "detail": "Сообщения закончились. Пополните баланс.", "balance": 0})
    if not store.reserve(tg, want):
        raise HTTPException(status_code=409, detail="Баланс изменился, попробуйте ещё раз")
    store.ensure_stream(tg)
    for _ in range(want):
        store.enqueue_tap(tg)
    after = store.get_user(tg) or {}
    return {"queued": want, "balance": after.get("balance", 0),
            "pending": store.pending_taps(tg), "sent": store.sent_total(tg)}


class SearchIn(BaseModel):
    kind: str = Field(pattern="^(people|groups|channels)$")
    days: int = Field(default=30, ge=1, le=90)
    language: str = Field(default="ru", pattern="^(ru|en|ru,en)$")
    keywords: str = Field(default="", max_length=160)
    min_members: int = Field(default=100, ge=0, le=500_000)
    min_chats: int = Field(default=0, ge=0, le=12)
    requests_only: bool = False
    people_mode: str | None = Field(default=None, pattern="^(mixed|requests|audience)$")
    freshness_hours: int = Field(default=0, ge=0, le=2160)
    source_days: int = Field(default=0, ge=0, le=90)
    city: str = Field(default="", max_length=80)
    comments_only: bool = False
    match_min: int = Field(default=100, ge=60, le=100)
    exclude_keywords: str = Field(default="", max_length=160)
    global_groups: bool = False


class SearchBatchIn(BaseModel):
    searches: list[SearchIn] = Field(min_length=1, max_length=3)


class SearchGoalIn(BaseModel):
    goal: str = Field(default="", max_length=600)


class SearchSetupIn(BaseModel):
    goal: str = Field(max_length=600)
    niche: str = Field(max_length=300)


class SearchFeedbackIn(BaseModel):
    result_key: str = Field(pattern="^[a-f0-9]{32}$")
    suitable: bool
    reason: str = Field(default="", max_length=400)


def require_search_flow() -> None:
    if not search_flow():
        raise HTTPException(status_code=404, detail="Не найдено")


def _owned_search(tg_id: int, search_id: int) -> dict:
    search = store.get_search(tg_id, search_id)
    if search is None:
        raise HTTPException(status_code=404, detail="Поиск не найден")
    return search


@router.get("/api/search-goal", dependencies=[Depends(require_search_flow)])
def search_goal(user: dict = Depends(current_user)) -> dict:
    return {"goal": store.get_search_goal(user["tg_id"])}


@router.post("/api/search-goal", dependencies=[Depends(require_search_flow)])
def save_search_goal(body: SearchGoalIn, user: dict = Depends(current_user)) -> dict:
    if not body.goal.strip():
        raise HTTPException(422, "Укажите цель поиска")
    if not store.set_search_goal(user["tg_id"], body.goal):
        raise HTTPException(409, "Укажите канал или нишу и завершите текущий поиск перед сменой цели")
    return search_goal(user)


@router.post("/api/search-setup", dependencies=[Depends(require_search_flow)])
def save_search_setup(body: SearchSetupIn, user: dict = Depends(current_user)) -> dict:
    goal, niche = body.goal.strip(), " ".join(body.niche.split())
    if not goal or len(niche) < channel.MIN_TOPIC_LEN:
        raise HTTPException(422, "Заполните цель поиска и описание ниши")
    saved = store.set_search_setup(user["tg_id"], goal, niche)
    if saved is None:
        raise HTTPException(409, "Дождитесь окончания поиска или подключения канала")
    return {"goal": goal, "channel": _channel_view(saved), "group_defaults": finder.group_defaults(saved)}


@router.get("/api/searches", dependencies=[Depends(require_search_flow)])
def searches(user: dict = Depends(current_user)) -> list[dict]:
    return store.list_searches(user["tg_id"])


@router.post("/api/searches/{search_id}/feedback", dependencies=[Depends(require_search_flow)])
def search_feedback(search_id: int, body: SearchFeedbackIn, user: dict = Depends(current_user)) -> dict:
    if not store.save_search_feedback(user["tg_id"], search_id, body.result_key, body.suitable, body.reason):
        raise HTTPException(404, "Результат не найден")
    return {"suitable": body.suitable, "reason": body.reason.strip()}


@router.get("/api/searches/{search_id}/quality", dependencies=[Depends(require_search_flow)])
def search_quality(search_id: int, user: dict = Depends(current_user)) -> dict:
    result = store.search_quality(user["tg_id"], search_id)
    if result is None:
        raise HTTPException(404, "Поиск не найден")
    return result


@router.post("/api/searches", dependencies=[Depends(require_search_flow)])
def create_search(body: SearchIn, user: dict = Depends(current_user)) -> dict:
    search_id = store.create_search(user["tg_id"], body.kind, body.model_dump(exclude={"kind"}),
                                    require_setup=True, window_seconds=finder.SEARCH_WINDOW_SECONDS)
    if search_id is None:
        raise HTTPException(status_code=409, detail="Проверьте цель, описание ниши и готовность канала")
    return {"id": search_id}


@router.post("/api/search-batches", dependencies=[Depends(require_search_flow)])
def create_search_batch(body: SearchBatchIn, user: dict = Depends(current_user)) -> dict:
    if len({item.kind for item in body.searches}) != len(body.searches):
        raise HTTPException(422, "Типы поиска не должны повторяться")
    specs = [(item.kind, item.model_dump(exclude={"kind"})) for item in body.searches]
    batch = store.create_search_batch(user["tg_id"], specs, require_setup=True,
                                       window_seconds=finder.SEARCH_WINDOW_SECONDS)
    if batch is None:
        raise HTTPException(status_code=409, detail="Проверьте цель, описание ниши и готовность канала")
    return {"id": batch}


def _search_batch(tg_id: int, batch: int, *, cancel: bool = False) -> dict:
    rows = store.get_search_batch(tg_id, batch, cancel=cancel)
    if rows is None:
        raise HTTPException(404, "Поиск не найден")
    return {"items": [{"kind": row["kind"], "status": row["status"], "count": len(row["items"]),
                      "reason": "review_goal" if (not row["filters"].get("_window_seconds") and
                                                   row["filters"].get("_policy", {}).get("blocked")) else None} for row in rows]}


@router.get("/api/search-batches/{batch}", dependencies=[Depends(require_search_flow)])
def search_batch(batch: int, user: dict = Depends(current_user)) -> dict:
    return _search_batch(user["tg_id"], batch)


@router.post("/api/search-batches/{batch}/cancel", dependencies=[Depends(require_search_flow)])
def cancel_search_batch(batch: int, user: dict = Depends(current_user)) -> dict:
    return _search_batch(user["tg_id"], batch, cancel=True)


@router.get("/api/search-feed", dependencies=[Depends(require_search_flow)])
def search_feed(user: dict = Depends(current_user)) -> dict:
    return store.search_feed(user["tg_id"], outreach=True, dialogs=messenger_enabled(), live=True)


@router.get("/api/search-export/{kind}", dependencies=[Depends(require_search_flow)])
def search_export(kind: Literal['people', 'groups', 'channels'], response: Response,
                  user: dict = Depends(current_user)) -> dict:
    response.headers['Cache-Control'] = 'no-store'
    return {'items': store.search_export(user['tg_id'], kind)}


@router.get("/api/searches/{search_id}", dependencies=[Depends(require_search_flow)])
def search_results(search_id: int, user: dict = Depends(current_user)) -> dict:
    search = _owned_search(user["tg_id"], search_id)
    items = search["items"]
    if search["kind"] == "people":
        items = [{"id": index, "name": item.get("name") or "Пользователь Telegram"}
                 for index, item in enumerate(items)]
    return {**{key: search[key] for key in ("id", "kind", "project", "project_kind", "status", "created_at")},
            "items": items}


class OutreachRecipient(BaseModel):
    search_id: int = Field(gt=0)
    id: int = Field(ge=0, le=100)


class OutreachIn(BaseModel):
    recipients: list[OutreachRecipient] = Field(min_length=1, max_length=MAX_PENDING_TAPS)
    text: str = Field(min_length=MIN_TEXT_LEN, max_length=1000)


@router.post("/api/search-outreach", response_model=None, dependencies=[Depends(require_search_flow)])
def search_outreach(body: OutreachIn, user: dict = Depends(current_user)) -> dict | JSONResponse:
    text = body.text.strip()
    if len(text) < MIN_TEXT_LEN:
        raise HTTPException(400, "Сообщение слишком короткое")
    status, count = store.enqueue_outreach(user["tg_id"], [(r.search_id, r.id) for r in body.recipients],
                                           text, MAX_PENDING_TAPS, free=free_mode())
    if status == "payment":
        return JSONResponse({"detail": "Недостаточно оплаченных сообщений",
                             "balance": store.paid_messages(user["tg_id"])}, status_code=402)
    if status != "queued":
        code, detail = {"missing": (404, "Получатель не найден"),
                        "busy": (429, "В очереди нет места для всей группы"),
                        "duplicate": (409, "Одному из получателей уже написали или поставили сообщение в очередь")}[status]
        raise HTTPException(code, detail)
    return {"queued": count, "balance": store.paid_messages(user["tg_id"]), "limit": MAX_PENDING_TAPS}
@router.post("/api/searches/{search_id}/cancel", dependencies=[Depends(require_search_flow)])
def cancel_search(search_id: int, user: dict = Depends(current_user)) -> dict:
    status = store.cancel_search(user["tg_id"], search_id)
    if status is None:
        raise HTTPException(status_code=404, detail="Поиск не найден")
    return {"status": status}


class SearchMessageIn(BaseModel):
    recipient: int = Field(ge=0, le=100)
    text: str = Field(min_length=MIN_TEXT_LEN, max_length=1000)


@router.post("/api/searches/{search_id}/message", dependencies=[Depends(require_search_flow)])
def message_search_result(search_id: int, body: SearchMessageIn, user: dict = Depends(current_user)) -> dict:
    tg_id = user["tg_id"]
    search = _owned_search(tg_id, search_id)
    if search["kind"] != "people" or search["status"] != "done" or body.recipient >= len(search["items"]):
        raise HTTPException(status_code=404, detail="Получатель не найден")
    text = body.text.strip()
    if len(text) < MIN_TEXT_LEN:
        raise HTTPException(status_code=400, detail=f"Напишите сообщение подлиннее (от {MIN_TEXT_LEN} символов)")
    item = search["items"][body.recipient]
    status = store.enqueue_selected(tg_id, search_id, item["username"], text, MAX_PENDING_TAPS, free=free_mode())
    if status == "payment":
        raise HTTPException(status_code=402, detail="Для отправки нужно одно оплаченное сообщение")
    if status != "queued":
        errors = {"missing": (404, "Получатель не найден"),
                  "busy": (429, "Дождитесь отправки предыдущих сообщений"),
                  "duplicate": (409, "Сообщение этому человеку уже отправлено или обработано")}
        code, detail = errors[status]
        raise HTTPException(status_code=code, detail=detail)
    return {"balance": store.paid_messages(tg_id), "pending": store.pending_taps(tg_id)}


@router.post("/api/session/{event}")
async def session_event(event: str, request: Request) -> dict:
    """Жизненный цикл мини-аппа: open при запуске, ping пока открыт, close при выходе.

    Подпись берём из заголовка, а при его отсутствии — из тела: на выходе страница шлёт
    событие через sendBeacon, а он заголовки ставить не умеет. Без этого самое важное
    событие — закрытие — терялось бы чаще всего.

    Пинг нужен потому, что мобильный вебвью часто закрывают молча. По последнему пингу
    сессию закроет уборщик, и в среднее не попадут часы висящей вкладки.
    """
    raw = request.headers.get("x-telegram-init-data") or ""
    if not raw:
        try:
            raw = ((await request.json()) or {}).get("initData") or ""
        except Exception:  # noqa: BLE001 — тела может не быть вовсе
            raw = ""
    try:
        data = bot.validate_init_data(raw)
    except bot.InitDataError as e:
        raise HTTPException(status_code=401, detail=str(e)) from None
    tg = int(data["user"]["id"])
    if event == "open":
        store.session_open(tg)
    elif event == "ping":
        store.session_ping(tg)
    elif event == "close":
        store.session_close(tg)
    else:
        raise HTTPException(status_code=404, detail="Неизвестное событие сессии")
    return {"ok": True}


@router.get("/api/service")
def service_state() -> dict:
    """Жив ли сервис и не идут ли техработы. Фронт опрашивает это раз в 15 секунд.

    Без авторизации намеренно: это проверка доступности, секретов она не отдаёт, а
    401 из-за просроченной подписи фронт принял бы за аварию и показал бы баннер
    техработ там, где всё в порядке.

    Режим включается без перезапуска — ключом maintenance в mini_state, либо
    переменной MINIAPP_MAINTENANCE на время плановых работ.
    """
    flag = (os.getenv("MINIAPP_MAINTENANCE", "") or "").strip().lower()
    if flag in ("1", "true", "yes", "on"):
        return {"maintenance": True, "reason": "env"}
    try:
        state = (store.state_get("maintenance") or "").strip().lower()
    except Exception:  # noqa: BLE001 — если база недоступна, это и есть авария
        return {"maintenance": True, "reason": "db"}
    return {"maintenance": state in ("1", "true", "yes", "on")}


@router.get("/api/stats")
def my_stats(user: dict = Depends(current_user)) -> dict:
    """Воронка покупателя: нажатия, бесплатная проба, покупки, время до отправки, сессии."""
    ids = [p["id"] for p in packs()]
    return store.funnel(user["tg_id"], pack_ids=ids)


@router.get("/api/ops/stats")
def ops_stats(user: dict = Depends(current_user)) -> dict:
    """То же по всем покупателям — для оператора."""
    if not _is_operator(user):
        raise HTTPException(status_code=403, detail="Недоступно")
    ids = [p["id"] for p in packs()]
    rows = [store.funnel(u["tg_id"], pack_ids=ids) for u in store.all_users()]
    rows = [r for r in rows if r]
    paid = [r for r in rows if r["first_purchase"]]
    avg = lambda xs: round(sum(xs) / len(xs), 1) if xs else None  # noqa: E731
    return {
        "packs_order": ids,
        "users": sorted(rows, key=lambda r: -(r["taps_total"] or 0)),
        "totals": {
            "users": len(rows),
            "with_purchase": len(paid),
            "conversion": round(len(paid) / len(rows), 3) if rows else 0.0,
            "taps": sum(r["taps_total"] or 0 for r in rows),
            "purchases": sum(r["purchases_count"] or 0 for r in rows),
            "packs": [sum(r["packs"][i] if i < len(r["packs"]) else 0 for r in rows) for i in range(len(ids))],
            "replied_leads": sum(r["replied_leads"] or 0 for r in rows),
            "replies_total": sum(r["replies_total"] or 0 for r in rows),
            "avg_send_s": avg([r["avg_send_s"] for r in rows if r["avg_send_s"] is not None]),
            "avg_session_s": avg([r["avg_session_s"] for r in rows if r["avg_session_s"] is not None]),
        },
    }


def require_messenger() -> None:
    if not messenger_enabled():
        raise HTTPException(status_code=404, detail="Раздел «Чаты» временно недоступен")


@router.get("/api/chats", dependencies=[Depends(require_messenger)])
def chats(user: dict = Depends(current_user)) -> dict:
    return {"chats": store.user_conversations(user["tg_id"])}


def _own_conversation(conv_id: int, user: dict) -> None:
    if store.conversation_owner(conv_id) != user["tg_id"]:
        raise HTTPException(status_code=404, detail="Диалог не найден")


@router.get("/api/chats/{conv_id}", dependencies=[Depends(require_messenger)])
async def chat(conv_id: int, user: dict = Depends(current_user)) -> dict:
    from data import inbox
    _own_conversation(conv_id, user)
    if inbox.needs_hydration(conv_id):
        try:
            await hydrate(conv_id)
        except InboxError:
            pass
    inbox.mark_read(conv_id)
    conv = inbox.get_conversation(conv_id) or {}
    edited = store.edited_ids(conv_id)
    messages = []
    for m in inbox.get_messages(conv_id):
        if m["status"] == "deleted":
            continue
        mine = m["direction"] == "out" and m["status"] == "ok" and bool(m["tg_id"])
        messages.append({"id": m["id"], "out": m["direction"] == "out", "text": m["text"],
                         "at": m["sent_at"], "status": m["status"], "via": m["via"],
                         "edited": m["tg_id"] in edited,
                         "can_delete": mine, "can_edit": mine and _editable_age(m["sent_at"])})
    username = (conv.get("username") or "").lstrip("@")
    return {"chat": {"id": conv_id, "name": conv.get("display_name") or conv.get("username"),
                     "username": conv.get("username"),
                     "tg_url": f"https://t.me/{username}" if username else None,
                     "can_reply": not _account_banned(conv.get("account"))},
            "messages": messages}


def _account_banned(account: str | None) -> bool:
    """Аккаунт, с которого ушло первое сообщение, забанен: отвечать отсюда нельзя, только в самом Telegram."""
    try:
        return bool(account) and (an.get_account(account) or {}).get("status") == "dead"
    except Exception:  # noqa: BLE001 — статус не прочитался: не лишаем человека ответа
        return False


class ReplyIn(BaseModel):
    text: str = Field(min_length=1, max_length=4096)


@router.post("/api/chats/{conv_id}/reply", dependencies=[Depends(require_messenger)])
async def reply(conv_id: int, body: ReplyIn, user: dict = Depends(current_user)) -> dict:
    _own_conversation(conv_id, user)
    from data import inbox
    if _account_banned((inbox.get_conversation(conv_id) or {}).get("account")):
        raise HTTPException(status_code=409, detail="Отсюда ответить нельзя: перейдите в Telegram")
    try:
        await send_reply(conv_id, body.text)
    except InboxError as e:
        raise HTTPException(status_code=409, detail=f"Не удалось отправить: {e}")
    return {"ok": True}


def _editable_age(sent_at: str | None) -> bool:
    """Telegram позволяет править сообщение только первые двое суток."""
    try:
        d = datetime.fromisoformat(str(sent_at))
    except ValueError:
        return True                       # не смогли разобрать время: пусть решает Telegram
    if d.tzinfo is None:
        d = d.replace(tzinfo=timezone.utc)
    return datetime.now(timezone.utc) - d <= timedelta(hours=EDIT_WINDOW_HOURS)


@router.patch("/api/chats/{conv_id}/messages/{msg_id}", dependencies=[Depends(require_messenger)])
async def edit_msg(conv_id: int, msg_id: int, body: ReplyIn, user: dict = Depends(current_user)) -> dict:
    _own_conversation(conv_id, user)
    try:
        res = await edit_message(conv_id, msg_id, body.text)
    except InboxError as e:
        raise HTTPException(status_code=409, detail=f"Не удалось изменить: {e}")
    store.mark_edited(conv_id, res["tg_id"])
    store.refresh_last_message(conv_id)
    return {"ok": True}


@router.delete("/api/chats/{conv_id}/messages/{msg_id}", dependencies=[Depends(require_messenger)])
async def delete_msg(conv_id: int, msg_id: int, user: dict = Depends(current_user)) -> dict:
    _own_conversation(conv_id, user)
    try:
        await delete_message(conv_id, msg_id)
    except InboxError as e:
        raise HTTPException(status_code=409, detail=f"Не удалось удалить: {e}")
    store.refresh_last_message(conv_id)
    return {"ok": True}


# ──────────────────────────────────────────────────────────────────────────
#  Поддержка: покупатель пишет «поддержке», отвечает оператор из Telegram через бота
# ──────────────────────────────────────────────────────────────────────────
#
# Покупатель не видит, кто отвечает: в приложении и в уведомлениях бота это просто «Поддержка».
# Оператор (MINIAPP_OPERATORS, имена без @) один раз открывает бота и нажимает Start, после чего
# сообщения покупателей приходят ему в бот, а ответ (Reply на сообщение) попадает в чат покупателя.

MAX_SUPPORT_LEN = 2000


def _operator_usernames() -> set[str]:
    return {x.strip().lstrip("@").lower() for x in os.getenv("MINIAPP_OPERATORS", "").split(",") if x.strip()}


def _operator_ids() -> list[int]:
    """Операторы из MINIAPP_OPERATORS, чей id уже известен. Убрали имя из списка — доступ пропал,
    даже если человек раньше открывал бота."""
    names = _operator_usernames()
    return [uid for uname, uid in store.operator_registry() if uname in names]


def _is_operator(user: dict) -> bool:
    """Оператор поддержки: имя в MINIAPP_OPERATORS. Первый вход запоминает его id: имя в Telegram
    можно сменить, id нет."""
    uid, uname = int(user["tg_id"]), (user.get("username") or "").lower()
    if uid in _operator_ids():
        return True
    if uname and uname in _operator_usernames() and not store.state_get(f"operator:{uname}"):
        store.state_set(f"operator:{uname}", str(uid))
        return True
    return False


def current_operator(user: dict = Depends(current_user)) -> dict:
    if not _is_operator(user):
        raise HTTPException(status_code=403, detail="Нет доступа")
    return user


def _support_view(rows: list[dict]) -> list[dict]:
    return [{"id": r["id"], "out": r["direction"] == "in", "text": r["text"], "at": r["created_at"]}
            for r in rows]


@router.get("/api/support")
def get_support(user: dict = Depends(current_user)) -> dict:
    tg = user["tg_id"]
    rows = store.support_messages(tg)
    store.support_mark_read(tg)
    return {"messages": _support_view(rows)}


class SupportIn(BaseModel):
    text: str = Field(min_length=1, max_length=MAX_SUPPORT_LEN)


@router.post("/api/support")
async def write_support(body: SupportIn, user: dict = Depends(current_user)) -> dict:
    text = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", "", body.text).strip()
    if not text:
        raise HTTPException(status_code=400, detail="Напишите сообщение")
    store.support_add(user["tg_id"], "in", text)
    await _deliver_support()
    return {"messages": _support_view(store.support_messages(user["tg_id"]))}


async def _deliver_support() -> None:
    """Передаёт операторам новые сообщения покупателей. Что не дошло, уйдёт при следующей попытке."""
    ops = _operator_ids()
    if not ops:
        return
    for m in store.support_undelivered():
        name = " ".join(x for x in (m["first_name"], m["last_name"]) if x) or "Клиент"
        who = f"@{m['username']}" if m["username"] else f"id {m['tg_id']}"
        copies = []
        for op in ops:
            keyboard = ({"inline_keyboard": [[{"text": "Открыть обращения",
                                               "web_app": {"url": bot.app_url(f"ops={m['tg_id']}")}}]]}
                        if bot.public_url() else None)
            mid = await bot.deliver(op, f"Поддержка · {name} ({who})\n\n{m['text']}", keyboard=keyboard)
            if mid:
                copies.append((op, mid))
        if copies:
            store.support_mark_delivered(m["id"], copies)


async def _handle_operator(msg: dict) -> bool:
    """Сообщение от оператора поддержки. True — обработано, покупателю приветствие не нужно."""
    frm = msg.get("from") or {}
    uid, chat_id = frm.get("id"), (msg.get("chat") or {}).get("id")
    if not uid or not chat_id:
        return False
    uname = (frm.get("username") or "").lower()
    first_contact = uname in _operator_usernames() and not store.state_get(f"operator:{uname}")
    if uid not in _operator_ids() and not first_contact:
        return False
    if first_contact:           # аккаунт запоминаем по id: дальше имя в Telegram уже ничего не решает
        store.state_set(f"operator:{uname}", str(uid))
        await bot.send(chat_id, "Вы подключены как поддержка. Сообщения клиентов будут приходить сюда. "
                                "Чтобы ответить, ответьте (Reply) на сообщение клиента.")
        await _deliver_support()
        return True
    text = (msg.get("text") or "").strip()
    reply = msg.get("reply_to_message") or {}
    if text.startswith("/start"):        # оператор уже открывал приложение, теперь нажал Start в боте
        await bot.send(chat_id, "Вы подключены как поддержка. Сообщения клиентов будут приходить сюда. "
                                "Чтобы ответить, ответьте (Reply) на сообщение клиента или откройте обращения в приложении.")
        await _deliver_support()
        return True
    if not text:
        return True
    row = store.support_find_by_operator_msg(chat_id, reply["message_id"]) if reply.get("message_id") else None
    if row is None:
        await bot.send(chat_id, "Чтобы ответить клиенту, ответьте (Reply) на его сообщение.")
        return True
    await _support_reply(row["tg_id"], text)
    await bot.send(chat_id, "✓ Ответ отправлен")
    return True


async def _support_reply(tg_id: int, text: str) -> None:
    """Ответ поддержки покупателю: в его чат поддержки; в бот только если приложение у него закрыто."""
    text = text[:MAX_SUPPORT_LEN]
    store.support_add(tg_id, "out", text)
    store.ops_mark_read(tg_id)
    if not app_is_open(tg_id):
        lang = bot.lang_of(store.get_user(tg_id))
        await bot.send(tg_id, bot.support_text(text, lang), button=bot.tx("open", lang), query="support=1")


# Панель оператора: все обращения людей, сортировка по времени, ответ прямо в приложении.

def _person(r: dict) -> str:
    return " ".join(x for x in (r.get("first_name"), r.get("last_name")) if x) or (
        f"@{r['username']}" if r.get("username") else f"id {r['tg_id']}")


@router.get("/api/ops/threads")
def ops_threads(order: str = "new", filter: str = "all", q: str = "",
                user: dict = Depends(current_operator)) -> dict:
    data = store.ops_threads("old" if order == "old" else "new", filter == "waiting", q)
    return {"threads": [{"id": r["tg_id"], "name": _person(r), "username": r["username"],
                         "last_text": r["last_text"], "last_at": r["last_at"], "waiting": r["last_dir"] == "in",
                         "unread": r["unread"], "total": r["total"]} for r in data["threads"]],
            "counts": data["counts"]}


@router.get("/api/ops/threads/{tg_id}")
def ops_thread(tg_id: int, user: dict = Depends(current_operator)) -> dict:
    person = store.get_user(tg_id)
    rows = store.support_messages(tg_id)
    if person is None or not rows:
        raise HTTPException(status_code=404, detail="Обращение не найдено")
    store.ops_mark_read(tg_id)
    return {"user": {"id": tg_id, "name": _person({**person, "tg_id": tg_id}), "username": person.get("username")},
            "messages": [{"id": r["id"], "out": r["direction"] == "out", "text": r["text"], "at": r["created_at"]}
                         for r in rows]}


@router.post("/api/ops/threads/{tg_id}/reply")
async def ops_reply(tg_id: int, body: SupportIn, user: dict = Depends(current_operator)) -> dict:
    if store.get_user(tg_id) is None or not store.support_messages(tg_id, 1):
        raise HTTPException(status_code=404, detail="Обращение не найдено")
    text = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", "", body.text).strip()
    if not text:
        raise HTTPException(status_code=400, detail="Напишите сообщение")
    await _support_reply(tg_id, text)
    return ops_thread(tg_id, user)


def _outreach_terms_url() -> str | None:
    # Без опубликованных условий новые счета не выставляем.
    raw = os.getenv("MINIAPP_OUTREACH_TERMS_URL", "").strip()
    if len(raw) > 1024 or any(ch.isspace() or ord(ch) < 32 for ch in raw) or "\\" in raw:
        return None
    try:
        url = urlsplit(raw)
        return raw if url.scheme == "https" and url.hostname and not url.username and not url.password else None
    except ValueError:
        return None


@router.get("/api/packs")
def get_packs(user: dict = Depends(current_user)) -> dict:
    rubles = {pack["id"]: pack["rub"] for pack in yookassa.PACKS}
    if user["tg_id"] == yookassa.OWNER_ID:
        rubles[TEST_PACK["id"]] = 1
    catalog = [{**pack, "rub": rubles.get(pack["id"])} for pack in packs_for_user(user)]
    if search_flow():
        # В Mini App покупка цифровой услуги идёт только через Telegram Stars.
        catalog = [{k: v for k, v in p.items() if k not in ("rub", "usdt")} for p in catalog]
        return {"packs": catalog, "methods": [METHODS[0]], "rub_available": False,
                "terms_url": _outreach_terms_url()}
    return {"packs": catalog, "methods": visible_methods(), "rub_available": yookassa.active()}


@router.post("/api/checkout-link")
def checkout_link(response: Response, user: dict = Depends(current_user)) -> dict:
    if search_flow() or not yookassa.active():
        raise HTTPException(status_code=409, detail="Оплата в рублях временно недоступна")
    response.headers["Cache-Control"] = "no-store"
    return {"url": yookassa.public_url() + "/", "code": yookassa.issue_login_code(user["tg_id"], handoff=True)}


class InvoiceIn(BaseModel):
    pack_id: str
    method: str = "stars"
    accepted_terms: str | None = Field(default=None, max_length=1024)


@router.post("/api/invoice")
async def invoice(body: InvoiceIn, user: dict = Depends(current_user)) -> dict:
    if free_mode():
        raise HTTPException(status_code=409, detail="Сейчас сообщения отправляются бесплатно")
    terms_url = None
    if search_flow():
        if body.method != "stars":
            raise HTTPException(status_code=400, detail="В приложении оплата доступна через Telegram Stars")
        terms_url = _outreach_terms_url()
        if not terms_url or body.accepted_terms != terms_url:
            raise HTTPException(status_code=409, detail="Откройте актуальные условия покупки и подтвердите согласие")
    pack = next((p for p in packs_for_user(user) if p["id"] == body.pack_id), None)
    if pack is None:
        raise HTTPException(status_code=404, detail="Пакет не найден")
    if body.method == "crypto":
        if not crypto.enabled() or not pack.get("usdt"):
            raise HTTPException(status_code=400, detail="Этот способ оплаты пока недоступен")
        try:
            result = crypto.create_invoice(user["tg_id"], pack)
            payment = store.get_payment_by_payload(result["payload"])
            payment_log.info("[payment] invoice_created id=%s method=crypto", payment["id"])
            return result
        except RuntimeError as e:
            log.warning("[miniapp] заказ USDT не создан: %s", e)
            raise HTTPException(status_code=503, detail="Не удалось создать счёт, попробуйте позже")
    if body.method != "stars":
        raise HTTPException(status_code=400, detail="Этот способ оплаты пока недоступен")
    payload = "mini-" + secrets.token_hex(12)
    payment_id = store.create_payment(user["tg_id"], pack_id=pack["id"], messages=int(pack["messages"]),
                                      amount=int(pack["stars"]), currency="XTR", method="stars", payload=payload,
                                      terms_url=terms_url)
    try:
        link = await bot.create_stars_invoice(
            title=f"{pack['messages']} сообщений",
            description="Пополнение баланса «Клиент в один клик»",
            payload=payload, label=f"{pack['messages']} сообщений", stars=int(pack["stars"]))
    except Exception as e:  # noqa: BLE001
        log.warning("[miniapp] счёт не создан: %s", e)
        raise HTTPException(status_code=502, detail="Не удалось создать счёт, попробуйте ещё раз")
    payment_log.info("[payment] invoice_created id=%s method=stars", payment_id)
    return {"link": link, "payload": payload}


@router.get("/api/invoice/{payload}")
def invoice_status(payload: str, user: dict = Depends(current_user)) -> dict:
    """Server-confirmed payment status for both Stars and USDT, visible only to its owner."""
    pay = store.get_payment_by_payload(payload)
    if pay is None or pay["tg_id"] != user["tg_id"]:
        raise HTTPException(status_code=404, detail="Заказ не найден")
    return {"status": pay["status"], "balance": (store.get_user(user["tg_id"]) or {}).get("balance", 0),
            **({"search_balance": store.paid_messages(user["tg_id"])} if search_flow() else {})}


class PaymentEventIn(BaseModel):
    payload: str = Field(min_length=1, max_length=80)
    event: Literal["opened", "paid", "pending", "failed", "cancelled", "open_failed"]
    platform: str = Field(default="unknown", max_length=32, pattern=r"^[a-zA-Z0-9_.-]+$")
    version: str = Field(default="unknown", max_length=32, pattern=r"^[a-zA-Z0-9_.-]+$")
    error_code: str = Field(default="none", max_length=64, pattern=r"^[a-zA-Z0-9_.-]+$")


@router.post("/api/payment-event")
def payment_event(body: PaymentEventIn, user: dict = Depends(current_user)) -> dict:
    pay = store.get_payment_by_payload(body.payload)
    if pay is None or pay["tg_id"] != user["tg_id"]:
        raise HTTPException(status_code=404, detail="Заказ не найден")
    # Diagnostic events never change the balance or the trusted payment status.
    payment_log.info("[payment] client id=%s event=%s platform=%s version=%s code=%s",
             pay["id"], body.event, body.platform, body.version, body.error_code)
    return {"ok": True}


async def _crypto_notify(kind: str, data: dict) -> None:
    """Результат проверки переводов: покупателю — «оплата получена», операторам — перевод без заказа."""
    if kind == "paid":
        if not app_is_open(data["tg_id"]):
            lang = bot.lang_of(store.get_user(data["tg_id"]))
            await bot.send(data["tg_id"], bot.paid_text(data["messages"], lang), button=bot.tx("open", lang))
        return
    text = (f"Перевод USDT без заказа: {data['amount']} USDT\nотправитель {data.get('from')}\n"
            f"транзакция {data.get('transaction_id')}\nСумма не совпала ни с одним заказом: начислить можно вручную.")
    for op in _operator_ids():
        await bot.send(op, text)


@router.get("/api/payments")
def payments(user: dict = Depends(current_user)) -> dict:
    return {"payments": store.list_payments(user["tg_id"])}


# ──────────────────────────────────────────────────────────────────────────
#  Вебхук бота
# ──────────────────────────────────────────────────────────────────────────

@router.post("/bot/webhook", include_in_schema=False)
async def webhook(request: Request,
                  x_telegram_bot_api_secret_token: str = Header(default="")) -> dict:
    if not secrets.compare_digest(x_telegram_bot_api_secret_token, bot.webhook_secret()):
        raise HTTPException(status_code=403, detail="forbidden")
    update = await request.json()
    try:
        await _handle_update(update)
    except Exception:  # noqa: BLE001
        log.exception("[miniapp-bot] апдейт не обработан")
        if update.get("pre_checkout_query") or (update.get("message") or {}).get("successful_payment"):
            # A failed credit must be retried by Telegram rather than acknowledged and lost.
            raise HTTPException(status_code=503, detail="Payment processing unavailable") from None
    return {"ok": True}


def _stars_payment_matches(pay: dict | None, data: dict, payer_id: int | None) -> bool:
    return bool(pay and pay["method"] == "stars" and pay["currency"] == "XTR"
                and pay["tg_id"] == payer_id and data.get("currency") == "XTR"
                and pay["amount"] == data.get("total_amount")
                and (pay["pack_id"] != TEST_PACK["id"] or payer_id == TEST_PACK_USER_ID))


async def _handle_update(update: dict) -> None:
    pcq = update.get("pre_checkout_query")
    if pcq:
        pay = store.get_payment_by_payload(pcq.get("invoice_payload", ""))
        ok = bool(pay and _stars_payment_matches(pay, pcq, (pcq.get("from") or {}).get("id"))
                  and pay["status"] == "pending"
                  and (not search_flow() or (not free_mode() and pay.get("terms_url")
                                             and pay["terms_url"] == _outreach_terms_url())))
        params = {"pre_checkout_query_id": pcq["id"], "ok": ok}
        if not ok:
            lang = bot.lang_of(store.get_user(pcq["from"]["id"]) if pcq.get("from") else None)
            params["error_message"] = bot.tx("stale_invoice", lang)
        await bot.call("answerPreCheckoutQuery", **params)
        payment_log.info("[payment] pre_checkout id=%s accepted=%s", pay["id"] if pay else "unknown", ok)
        return

    cq = update.get("callback_query")
    if cq:
        await _handle_lang_choice(cq)
        return

    msg = update.get("message") or {}
    chat_id = (msg.get("chat") or {}).get("id")
    if not chat_id:
        return

    if (msg.get("text") or "").strip() in ("/start paylogin", "/weblogin"):
        frm = msg.get("from") or {}
        if (msg.get("chat") or {}).get("type") != "private" or frm.get("id") != chat_id:
            return
        store.upsert_user(chat_id, username=frm.get("username"),
                          first_name=frm.get("first_name"), last_name=frm.get("last_name"))
        try:
            code = yookassa.issue_login_code(chat_id)
        except HTTPException as error:
            await bot.send(chat_id, str(error.detail))
            return
        await bot.call("sendMessage", chat_id=chat_id,
                       text="Код входа на сайт «Клиент в один клик»:\n\n" + code
                       + "\n\nВведите его на странице, где запросили вход. Код действует 10 минут. "
                         "Не сообщайте его другим людям.")
        return
    command = (msg.get("text") or "").strip().split(maxsplit=1)
    if (command and command[0].lower().split("@", 1)[0] == "/terms"
            and (msg.get("chat") or {}).get("type") == "private" and (msg.get("from") or {}).get("id") == chat_id):
        terms = _outreach_terms_url()
        await bot.send(chat_id, f"Условия покупки попыток: {terms}" if terms else "Условия покупки пока не опубликованы.")
        return
    if (command and command[0].lower().split("@", 1)[0] == "/paysupport"
            and (msg.get("chat") or {}).get("type") == "private" and (msg.get("from") or {}).get("id") == chat_id):
        await bot.send(chat_id, "По оплате и возвратам напишите в поддержку сервиса. Не отправляйте пароли или платёжные данные.",
                       button="Поддержка по оплате", query="support=1")
        return
    if not msg.get("successful_payment") and await _handle_operator(msg):
        return
    paid = msg.get("successful_payment")
    if paid:
        pay = store.get_payment_by_payload(paid.get("invoice_payload", ""))
        if not _stars_payment_matches(pay, paid, (msg.get("from") or {}).get("id")) or not paid.get("telegram_payment_charge_id"):
            payment_log.error("[payment] rejected_receipt id=%s", pay["id"] if pay else "unknown")
            return
        res = store.mark_paid(paid.get("invoice_payload", ""),
                              charge_id=paid.get("telegram_payment_charge_id"))
        if res:
            payment_log.info("[payment] credited id=%s method=stars messages=%s", res["id"], res["messages"])
            lang = bot.lang_of(store.get_user(res["tg_id"]))
            await bot.send(chat_id, bot.paid_text(res["messages"], lang), button=bot.tx("open", lang))
        return
    # Любое сообщение боту (в том числе /start) — приветствие с кнопкой приложения:
    # всё общение с покупателем идёт в самом Mini App.
    if (msg.get("text") or "").strip():
        frm = msg.get("from") or {}
        user = store.upsert_user(int(frm.get("id") or chat_id), username=frm.get("username"),
                                 first_name=frm.get("first_name"), last_name=frm.get("last_name"))
        if user.get("lang") not in bot.LANGS:       # первый разговор с ботом: сначала выбор языка
            await bot.send(chat_id, bot.LANG_PROMPT, keyboard=bot.lang_keyboard())
            return
        lang = bot.lang_of(user)
        await bot.send(chat_id, bot.tx(welcome_key(), lang),
                       button=bot.tx("open_app", lang))


async def _handle_lang_choice(cq: dict) -> None:
    """Нажата кнопка «1 Русский» или «2 English» под вопросом о языке."""
    lang = (cq.get("data") or "").removeprefix("lang:")
    frm, msg = cq.get("from") or {}, cq.get("message") or {}
    try:
        await bot.call("answerCallbackQuery", callback_query_id=cq["id"])
    except Exception:  # noqa: BLE001 — кнопка отвечает и без этого
        pass
    if lang not in bot.LANGS or not frm.get("id"):
        return
    store.upsert_user(int(frm["id"]), username=frm.get("username"), first_name=frm.get("first_name"),
                      last_name=frm.get("last_name"))
    store.set_lang(int(frm["id"]), lang)
    chat_id = (msg.get("chat") or {}).get("id") or frm["id"]
    if msg.get("message_id"):
        try:
            await bot.call("deleteMessage", chat_id=chat_id, message_id=msg["message_id"])
        except Exception:  # noqa: BLE001
            pass
    await bot.send(chat_id, bot.tx(welcome_key(), lang),
                   button=bot.tx("open_app", lang))


def welcome_key() -> str:
    if free_mode():
        return "welcome_free"
    return "welcome_search" if search_flow() else "welcome"


# ──────────────────────────────────────────────────────────────────────────
#  Уведомления об ответах
# ──────────────────────────────────────────────────────────────────────────

async def _notify_replies(cursor: int) -> int:
    """Новые сообщения от людей: бот пишет покупателю, только если приложение у него закрыто."""
    if not messenger_enabled():
        latest = store.max_inbound_id()
        if latest > cursor:
            store.state_set("notify_cursor", str(latest))
        return max(cursor, latest)
    rows = store.inbound_since(cursor)
    notified: set[tuple[int, int]] = set()
    for r in rows:
        cursor = max(cursor, r["msg_id"])
        key = (r["tg_id"], r["conv_id"])
        if key in notified or app_is_open(r["tg_id"]):
            continue
        notified.add(key)
        lang = bot.lang_of(r)
        who = r["display_name"] or (f"@{r['username']}" if r["username"] else None)
        await bot.send(r["tg_id"], bot.reply_text(who, r["text"], lang),
                       button=bot.tx("reply_button", lang), query=f"chat={r['conv_id']}")
    if rows:
        store.state_set("notify_cursor", str(cursor))
    return cursor


async def _notify_loop() -> None:
    cursor_raw = store.state_get("notify_cursor")
    cursor = int(cursor_raw) if cursor_raw and cursor_raw.isdigit() else store.max_inbound_id()
    store.state_set("notify_cursor", str(cursor))
    while True:
        try:
            await asyncio.sleep(NOTIFY_INTERVAL_SEC)
            cursor = await _notify_replies(cursor)
            await _deliver_support()
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001
            log.exception("[miniapp] уведомления: итерация не удалась")


_notify_task: asyncio.Task | None = None
_tap_task: asyncio.Task | None = None
_parse_task: asyncio.Task | None = None
_crypto_task: asyncio.Task | None = None


async def startup() -> None:
    global _notify_task, _tap_task, _parse_task, _crypto_task
    store.init_store()
    yookassa.startup()
    if not bot.bot_token():
        log.info("[miniapp] MINIAPP_BOT_TOKEN не задан — Mini App выключено")
        return
    await bot.setup()
    _notify_task = asyncio.create_task(_notify_loop())
    _tap_task = asyncio.create_task(sender.worker_loop())
    _parse_task = asyncio.create_task(finder.worker_loop())
    _crypto_task = asyncio.create_task(crypto.loop(_crypto_notify))
    resumed = channel.resume_pending()
    if resumed:
        log.info("[miniapp] заново читаем каналы после перезапуска: %d", resumed)


async def shutdown() -> None:
    await yookassa.shutdown()
    for t in (_notify_task, _tap_task, _parse_task, _crypto_task):
        if t is not None:
            t.cancel()
    await bot.close()
