"""Independent web checkout with Telegram login and verified YooKassa credits."""

import asyncio
import hashlib
import json
import logging
import os
from pathlib import Path
import re
import secrets
import time
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from urllib.parse import urlsplit

import httpx
from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.responses import FileResponse, PlainTextResponse
from pydantic import BaseModel, Field

from data import miniapp_store as store
from . import miniapp_bot as bot
from .miniapp_features import free_mode

router = APIRouter(prefix="/pay", tags=["web-payment"])
log = logging.getLogger("uvicorn.error.payments")
COOKIE = "oc_web_session"
OWNER_ID = 902585472
METHODS = [
    {"id": "sbp", "title": "СБП", "type": "sbp"},
    {"id": "card", "title": "Банковская карта", "type": "bank_card"},
    {"id": "sber", "title": "SberPay", "type": "sberbank"},
    {"id": "tpay", "title": "T-Pay", "type": "tinkoff_bank"},
]
PACKS = [
    {"id": "p100", "messages": 100, "rub": 400},
    {"id": "p200", "messages": 200, "rub": 800},
    {"id": "p500", "messages": 500, "rub": 2000},
]
_task = None


def digest(value):
    return hashlib.sha256(value.encode()).hexdigest()


def public_url():
    return os.environ["YOOKASSA_WEB_URL"].rstrip("/")


def active():
    return (os.getenv("YOOKASSA_ENABLED") == "1"
            and os.getenv("YOOKASSA_RECEIPT_MODE") == "npd_manual"
            and bool(os.getenv("YOOKASSA_SECRET_KEY")))


def init_tables():
    with store._conn() as connection:
        connection.executescript("""
            CREATE TABLE IF NOT EXISTS yk_login (
                hash TEXT PRIMARY KEY, tg_id INTEGER NOT NULL, expires REAL NOT NULL
            );
            CREATE TABLE IF NOT EXISTS yk_sessions (
                hash TEXT PRIMARY KEY, tg_id INTEGER NOT NULL, csrf TEXT NOT NULL, expires REAL NOT NULL
            );
            CREATE TABLE IF NOT EXISTS yk_rate (
                bucket TEXT PRIMARY KEY, count INTEGER NOT NULL, expires REAL NOT NULL
            );
            CREATE TABLE IF NOT EXISTS yk_orders (
                payload TEXT PRIMARY KEY, tg_id INTEGER NOT NULL, client_key TEXT NOT NULL,
                method TEXT NOT NULL, email TEXT NOT NULL, request_json TEXT NOT NULL,
                payment_id TEXT UNIQUE, confirmation_url TEXT,
                created REAL NOT NULL, updated REAL NOT NULL,
                UNIQUE(tg_id, client_key)
            );
            CREATE INDEX IF NOT EXISTS yk_order_owner ON yk_orders(tg_id, created);
        """)


def rate_limit(bucket, maximum, seconds):
    now = time.time()
    with store._conn() as connection:
        connection.execute("BEGIN IMMEDIATE")
        connection.execute("DELETE FROM yk_rate WHERE expires < ?", (now,))
        row = connection.execute("SELECT count FROM yk_rate WHERE bucket=?", (bucket,)).fetchone()
        if row and row["count"] >= maximum:
            raise HTTPException(429, "Слишком много попыток. Попробуйте позже.")
        connection.execute(
            "INSERT INTO yk_rate VALUES (?,1,?) ON CONFLICT(bucket) DO UPDATE SET count=count+1",
            (bucket, now + seconds),
        )


def issue_login_code(tg_id, *, handoff=False):
    rate_limit("login-issue:" + str(tg_id), 5, 300)
    code = secrets.token_hex(16 if handoff else 8).upper()
    with store._conn() as connection:
        now = time.time()
        connection.execute("DELETE FROM yk_login WHERE expires<?", (now,))
        connection.execute("INSERT INTO yk_login VALUES (?,?,?)",
                           (digest(code), tg_id, now + (120 if handoff else 600)))
    return code


def session(request: Request):
    token = request.cookies.get(COOKIE, "")
    if not token:
        raise HTTPException(401, "Войдите через Telegram.")
    with store._conn() as connection:
        row = connection.execute("SELECT * FROM yk_sessions WHERE hash=? AND expires>?",
                                 (digest(token), time.time())).fetchone()
    if row is None:
        raise HTTPException(401, "Войдите через Telegram.")
    if request.method != "GET":
        require_origin(request)
        if not secrets.compare_digest(request.headers.get("x-csrf-token", ""), row["csrf"]):
            raise HTTPException(403, "Обновите страницу.")
    return dict(row)


def require_origin(request):
    origin = request.headers.get("origin", "")
    parsed = urlsplit(public_url())
    if origin != f"{parsed.scheme}://{parsed.netloc}":
        raise HTTPException(403, "Недопустимый источник запроса.")


class LoginIn(BaseModel):
    code: str = Field(min_length=16, max_length=32)


@router.get("/", include_in_schema=False)
def page():
    if free_mode():
        return PlainTextResponse("Сейчас поиск и сообщения бесплатны. Вернитесь в приложение «Клиент в один клик».",
                                 headers={"Cache-Control": "no-store"})
    return FileResponse(Path(__file__).with_name("yookassa.html"), headers={
        "Cache-Control": "no-store", "Referrer-Policy": "no-referrer",
        "X-Content-Type-Options": "nosniff", "X-Frame-Options": "DENY",
    })


@router.post("/api/login")
def login(body: LoginIn, request: Request, response: Response):
    require_origin(request)
    # nginx forwards the client address. The backend listens only on loopback.
    ip = request.headers.get("x-forwarded-for") or (request.client.host if request.client else "unknown")
    rate_limit("login-ip:" + digest(ip), 20, 300)
    code = body.code.strip().upper()
    token, csrf = secrets.token_urlsafe(32), secrets.token_urlsafe(24)
    with store._conn() as connection:
        connection.execute("BEGIN IMMEDIATE")
        row = connection.execute("SELECT * FROM yk_login WHERE hash=? AND expires>?",
                                 (digest(code), time.time())).fetchone()
        if row is None:
            raise HTTPException(401, "Код неверный или истёк. Получите новый код в боте.")
        connection.execute("DELETE FROM yk_login WHERE hash=?", (digest(code),))
        connection.execute("DELETE FROM yk_sessions WHERE expires<?", (time.time(),))
        connection.execute("INSERT INTO yk_sessions VALUES (?,?,?,?)",
                           (digest(token), row["tg_id"], csrf, time.time() + 86400))
    response.set_cookie(COOKIE, token, secure=True, httponly=True, samesite="strict",
                        path="/miniapp/pay/", max_age=86400)
    response.headers["Cache-Control"] = "no-store"
    return {"ok": True}


@router.post("/api/logout")
def logout(response: Response, user=Depends(session)):
    with store._conn() as connection:
        connection.execute("DELETE FROM yk_sessions WHERE hash=?", (user["hash"],))
    response.delete_cookie(COOKIE, path="/miniapp/pay/", secure=True, httponly=True, samesite="strict")
    return {"ok": True}


@router.get("/api/me")
def me(response: Response, user=Depends(session)):
    response.headers["Cache-Control"] = "no-store"
    person = store.get_user(user["tg_id"])
    packs = list(PACKS)
    if user["tg_id"] == OWNER_ID:
        packs.append({"id": "owner_test3", "messages": 3, "rub": 1, "badge": "Тест"})
    return {"name": person.get("first_name") or "Покупатель", "username": person.get("username"),
            "balance": person["balance"], "csrf": user["csrf"], "packs": packs, "methods": METHODS,
            "enabled": not free_mode() and active(), "owner": user["tg_id"] == OWNER_ID}


async def provider_request(method, path, data=None, idempotence=None):
    headers = {"Idempotence-Key": idempotence} if idempotence else {}
    async with httpx.AsyncClient(timeout=20, follow_redirects=False) as client:
        response = await client.request(method, "https://api.yookassa.ru/v3" + path,
            auth=(os.environ["YOOKASSA_SHOP_ID"], os.environ["YOOKASSA_SECRET_KEY"]),
            headers=headers, json=data)
    if response.status_code >= 400:
        # Never log request bodies, Authorization, receipt addresses or raw provider responses.
        log.warning("[yookassa] request failed status=%s", response.status_code)
        raise HTTPException(502, "Не удалось получить ответ платёжного сервиса. Повторите проверку.")
    return response.json()


def get_order(payload, tg_id=None):
    with store._conn() as connection:
        row = connection.execute(
            "SELECT o.*, p.amount, p.messages, p.status FROM yk_orders o "
            "JOIN mini_payments p ON p.payload=o.payload WHERE o.payload=?", (payload,)).fetchone()
    if row is None or (tg_id is not None and row["tg_id"] != tg_id):
        raise HTTPException(404, "Заказ не найден.")
    return dict(row)


def verify_payment(order, payment):
    expected = json.loads(order["request_json"])
    try:
        amount = Decimal(payment["amount"]["value"])
        valid = (amount.is_finite() and amount == Decimal(order["amount"]) / 100
                 and payment["amount"]["currency"] == "RUB"
                 and payment["recipient"]["account_id"] == os.environ["YOOKASSA_SHOP_ID"]
                 and payment["test"] is False
                 and payment["metadata"]["order_id"] == order["payload"]
                 and payment["metadata"]["tg_id"] == str(order["tg_id"])
                 and payment["payment_method"]["type"] == expected["payment_method_data"]["type"])
    except (KeyError, TypeError, InvalidOperation):
        valid = False
    payment_id = payment.get("id", "")
    if not re.fullmatch(r"[0-9a-f-]{36}", payment_id):
        valid = False
    if order["payment_id"] and order["payment_id"] != payment_id:
        valid = False
    if not valid:
        log.error("[yookassa] payment verification rejected order=%s", order["payload"])
        raise HTTPException(502, "Данные платежа требуют проверки. Обратитесь в поддержку.")


def apply_payment(order, payment):
    verify_payment(order, payment)
    confirmation = payment.get("confirmation", {}).get("confirmation_url")
    if confirmation:
        url = urlsplit(confirmation)
        if url.scheme != "https" or url.hostname not in {"yoomoney.ru", "yookassa.ru"} or url.username or url.port:
            raise HTTPException(502, "Некорректный адрес платёжного сервиса.")
    credited = False
    with store._conn() as connection:
        connection.execute("BEGIN IMMEDIATE")
        current = connection.execute("SELECT payment_id FROM yk_orders WHERE payload=?", (order["payload"],)).fetchone()
        if current["payment_id"] and current["payment_id"] != payment["id"]:
            raise HTTPException(502, "Заказ требует проверки.")
        connection.execute(
            "UPDATE yk_orders SET payment_id=?, confirmation_url=COALESCE(?,confirmation_url),updated=? WHERE payload=?",
            (payment["id"], confirmation, time.time(), order["payload"]),
        )
        if payment["status"] == "succeeded" and payment.get("paid") is True:
            changed = connection.execute(
                "UPDATE mini_payments SET status='paid',charge_id=?,paid_at=? WHERE payload=? AND status!='paid'",
                (payment["id"], datetime.now(timezone.utc).isoformat(), order["payload"]),
            )
            if changed.rowcount:
                connection.execute("UPDATE mini_users SET balance=balance+? WHERE tg_id=?",
                                   (order["messages"], order["tg_id"]))
                credited = True
        elif payment["status"] == "canceled":
            connection.execute("UPDATE mini_payments SET status='failed' WHERE payload=? AND status!='paid'",
                               (order["payload"],))
    if credited:
        log.info("[yookassa] credited order=%s messages=%s", order["payload"], order["messages"])
        try:
            store.note_purchase(order["tg_id"], store.get_payment_by_payload(order["payload"])["pack_id"])
        except Exception:
            log.warning("[yookassa] purchase analytics update failed order=%s", order["payload"])
    return get_order(order["payload"])


async def reconcile(order):
    if order["payment_id"]:
        payment = await provider_request("GET", "/payments/" + order["payment_id"])
    else:
        # The persisted request and key make retries safe across process restarts.
        # YooKassa retains idempotence for 24 hours; never recreate unknown old orders.
        if time.time() - order["created"] > 23 * 3600:
            raise HTTPException(409, "Проверяем старый заказ. Обратитесь в поддержку.")
        payment = await provider_request("POST", "/payments",
                                         json.loads(order["request_json"]), order["payload"])
    return apply_payment(order, payment)


class OrderIn(BaseModel):
    pack_id: str
    method: str
    email: str = Field(min_length=5, max_length=254)
    request_id: str = Field(pattern=r"^[a-zA-Z0-9-]{16,64}$")


def reserve_order(body, user):
    packs = list(PACKS)
    if user["tg_id"] == OWNER_ID:
        packs.append({"id": "owner_test3", "messages": 3, "rub": 1})
    pack = next((p for p in packs if p["id"] == body.pack_id), None)
    method = next((m for m in METHODS if m["id"] == body.method), None)
    if pack is None or method is None:
        raise HTTPException(400, "Пакет или способ оплаты недоступен.")
    email = body.email.strip()
    if not re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]+", email):
        raise HTTPException(400, "Укажите корректную электронную почту для чека.")
    now = time.time()
    with store._conn() as connection:
        connection.execute("BEGIN IMMEDIATE")
        old = connection.execute("SELECT payload, request_json, email, method FROM yk_orders WHERE tg_id=? AND client_key=?",
                                 (user["tg_id"], body.request_id)).fetchone()
        if old:
            original = json.loads(old["request_json"])
            if (old["method"] != body.method or old["email"] != email
                    or original["metadata"]["pack_id"] != pack["id"]):
                raise HTTPException(409, "Параметры заказа изменились. Обновите страницу.")
            payload = old["payload"]
        else:
            count = connection.execute("SELECT count(*) FROM yk_orders WHERE tg_id=? AND created>?",
                                       (user["tg_id"], now - 3600)).fetchone()[0]
            if count >= 20:
                raise HTTPException(429, "Слишком много новых заказов. Попробуйте позже.")
            payload = "yk-" + secrets.token_hex(16)
            amount = pack["rub"] * 100
            data = {
                "amount": {"value": f"{Decimal(amount) / 100:.2f}", "currency": "RUB"},
                "payment_method_data": {"type": method["type"]},
                "confirmation": {"type": "redirect", "return_url": public_url() + "/?order=" + payload},
                "capture": True, "description": f"Клиент в один клик: {pack['messages']} сообщений",
                "metadata": {"order_id": payload, "tg_id": str(user["tg_id"]), "pack_id": pack["id"]},
            }
            connection.execute(
                "INSERT INTO mini_payments(tg_id,pack_id,messages,amount,currency,method,payload,created_at) "
                "VALUES(?,?,?,?,?,?,?,?)", (user["tg_id"], pack["id"], pack["messages"], amount, "RUB",
                "yookassa_" + body.method, payload, datetime.now(timezone.utc).isoformat()),
            )
            connection.execute(
                "INSERT INTO yk_orders(payload,tg_id,client_key,method,email,request_json,created,updated) "
                "VALUES(?,?,?,?,?,?,?,?)",
                (payload, user["tg_id"], body.request_id, body.method, email,
                 json.dumps(data, ensure_ascii=False), now, now),
            )
    return get_order(payload)


def order_view(order):
    person = store.get_user(order["tg_id"])
    return {"id": order["payload"], "status": order["status"], "messages": order["messages"],
            "rub": order["amount"] / 100, "method": order["method"],
            "confirmation_url": order["confirmation_url"], "balance": person["balance"]}


@router.post("/api/orders")
async def create_order(body: OrderIn, user=Depends(session)):
    if free_mode() or not active():
        raise HTTPException(503, "Приём платежей временно недоступен.")
    rate_limit("create:" + str(user["tg_id"]), 15, 60)
    order = reserve_order(body, user)
    try:
        order = await reconcile(order)
    except (httpx.HTTPError, HTTPException):
        # The order remains available for checking; no new idempotence key is generated.
        log.warning("[yookassa] order pending verification order=%s", order["payload"])
    return order_view(order)


@router.get("/api/orders/{payload}")
async def order_status(payload: str, response: Response, user=Depends(session)):
    response.headers["Cache-Control"] = "no-store"
    rate_limit("status:" + str(user["tg_id"]), 40, 60)
    order = get_order(payload, user["tg_id"])
    if order["status"] == "pending":
        try:
            order = await reconcile(order)
        except (httpx.HTTPError, HTTPException):
            pass
    return order_view(order)


@router.get("/api/receipts")
def receipts(response: Response, user=Depends(session)):
    if user["tg_id"] != OWNER_ID:
        raise HTTPException(403, "Недостаточно прав.")
    response.headers["Cache-Control"] = "no-store"
    with store._conn() as connection:
        rows = connection.execute(
            "SELECT o.payload,o.email,p.amount,p.messages,p.paid_at FROM yk_orders o "
            "JOIN mini_payments p ON o.payload=p.payload WHERE p.status='paid' ORDER BY p.paid_at DESC LIMIT 200"
        ).fetchall()
    return {"payments": [dict(r) for r in rows]}


@router.post("/webhook", include_in_schema=False)
async def webhook(request: Request):
    raw = await request.body()
    if len(raw) > 65536:
        raise HTTPException(413, "Payload too large")
    try:
        body = json.loads(raw)
        payment_id = body["object"]["id"]
    except (ValueError, KeyError, TypeError):
        raise HTTPException(400, "Invalid notification")
    if not isinstance(payment_id, str) or not re.fullmatch(r"[0-9a-f-]{36}", payment_id):
        raise HTTPException(400, "Invalid payment id")
    if body.get("type") != "notification" or body.get("event") not in {"payment.succeeded", "payment.canceled"}:
        return {"ok": True}
    # Always read authenticated provider data; the inbound body never authorizes credit.
    try:
        payment = await provider_request("GET", "/payments/" + payment_id)
        payload = payment.get("metadata", {}).get("order_id")
        if not isinstance(payload, str) or not payload.startswith("yk-"):
            return {"ok": True}
        order = get_order(payload)
        apply_payment(order, payment)
    except httpx.HTTPError:
        raise HTTPException(503, "Retry later")
    except HTTPException as error:
        if error.status_code == 404:
            return {"ok": True}
        raise
    return {"ok": True}


async def worker():
    while True:
        try:
            with store._conn() as connection:
                rows = connection.execute(
                    "SELECT o.payload FROM yk_orders o JOIN mini_payments p ON o.payload=p.payload "
                    "WHERE p.status='pending' AND o.created>? ORDER BY o.updated LIMIT 30",
                    (time.time() - 7 * 86400,),
                ).fetchall()
            for row in rows:
                try:
                    await reconcile(get_order(row["payload"]))
                except Exception:
                    log.warning("[yookassa] reconciliation deferred order=%s", row["payload"])
                    with store._conn() as connection:
                        connection.execute("UPDATE yk_orders SET updated=? WHERE payload=?", (time.time(), row["payload"]))
        except Exception:
            log.warning("[yookassa] reconciliation iteration failed")
        await asyncio.sleep(30)


def startup():
    global _task
    init_tables()
    if os.getenv("YOOKASSA_SECRET_KEY"):
        _task = asyncio.create_task(worker())


async def shutdown():
    if _task:
        _task.cancel()
        try:
            await _task
        except asyncio.CancelledError:
            pass
