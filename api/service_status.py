
import asyncio
import logging
import os
import time
from telethon.tl.functions import PingRequest
from .client_pool import pool
from optimizer import health
from data import analytics
import config

log = logging.getLogger(__name__)
MESSAGE = "Ведутся технические работы. Пожалуйста, попробуйте немного позже."
_last_check = 0.0
_available = False

def report_fault(component):
    # A single request or account failure must not stop every customer.
    log.warning("Mini App component reported a fault: %s", component)

def snapshot():
    now = time.monotonic()
    manual = os.getenv("MINIAPP_MAINTENANCE", "").lower() in ("1", "true", "yes")
    try:
        has_accounts = bool(eligible_clients())
    except Exception:
        log.exception("Cannot read account availability")
        has_accounts = False
    maintenance = manual or not has_accounts or not _available or now - _last_check > 90
    return {"maintenance": maintenance, "message": MESSAGE if maintenance else None}

def eligible_clients():
    from . import avatar_branding
    # Read-only Telegram ping verifies the complete connection through the proxy.
    candidates = []
    for name in pool.list_active():
        if avatar_branding.enabled() and not avatar_branding.can_use(name):
            continue
        client = pool.get(name)
        if client is not None and client.is_connected() and health.is_available(name):
            if analytics.sends_last_hours(name, 24) < config.DM_DAILY_LIMIT_PER_ACCOUNT:
                candidates.append(client)
    return candidates


async def check():
    candidates = eligible_clients()
    semaphore = asyncio.Semaphore(4)
    async def ping(client):
        async with semaphore:
            try:
                await asyncio.wait_for(client(PingRequest(ping_id=1)), timeout=5)
                return True
            except Exception:
                return False
    results = await asyncio.gather(*(ping(client) for client in candidates))
    return any(results)

async def loop():
    global _last_check, _available
    while True:
        try:
            _available = await check()
            _last_check = time.monotonic()
        except asyncio.CancelledError:
            raise
        except Exception:
            _available = False
            _last_check = time.monotonic()
            log.exception("Mini App availability check failed")
        await asyncio.sleep(30)
