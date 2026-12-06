"""YaraGuard AI server: qurilmalardan ma'lumot qabul qiladi, tahlil qiladi, Telegram bot orqali xabar beradi.

Ishga tushirish:  uvicorn app.main:app --host 0.0.0.0 --port 8000
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import logging
from pathlib import Path
from contextlib import asynccontextmanager

from fastapi import BackgroundTasks, Depends, FastAPI, Header, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from sqlalchemy.ext.asyncio import AsyncSession

from .appapi import router as app_router
from .config import get_settings
from .db import dispose_db, get_sessionmaker, init_db
from .service import BatchIn, device_by_token, ingest

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("yaraguard")


async def _token_guard(bot, dp) -> None:
    """Token bekor qilinsa (Unauthorized), Telegram'ga har 5 s da so'rov yuborishni to'xtatadi."""
    from aiogram.exceptions import TelegramUnauthorizedError
    while True:
        await asyncio.sleep(60)
        try:
            await bot.get_me()
        except TelegramUnauthorizedError:
            log.error("BOT_TOKEN bekor qilingan (Unauthorized): bot to'xtatildi. Yangi token qo'yib qayta deploy qiling.")
            with contextlib.suppress(Exception):
                await dp.stop_polling()
            return
        except Exception:
            pass


@asynccontextmanager
async def lifespan(app: FastAPI):
    await init_db()
    st = get_settings()
    app.state.bot = None
    tasks: list[asyncio.Task] = []
    if st.bot_token:
        from aiogram import Bot
        from aiogram.client.default import DefaultBotProperties
        from aiogram.enums import ParseMode

        from .bot import BOT_COMMANDS, build_dispatcher, offline_watchdog

        bot = Bot(st.bot_token, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
        try:
            me = await bot.get_me()
        except Exception as e:  # token bekor qilingan/xato: server baribir ishlashi kerak (ESP32 o'lchovlari)
            log.error("Telegram bot ishga tushmadi (%s). Faqat API ishlaydi — BOT_TOKEN ni tekshiring.", e)
            await bot.session.close()
        else:
            dp = build_dispatcher()
            app.state.bot = bot
            with contextlib.suppress(Exception):
                await bot.set_my_commands(BOT_COMMANDS)
            with contextlib.suppress(Exception):
                await bot.delete_webhook(drop_pending_updates=False)
            tasks.append(asyncio.create_task(dp.start_polling(bot, handle_signals=False)))
            tasks.append(asyncio.create_task(offline_watchdog(bot)))
            tasks.append(asyncio.create_task(_token_guard(bot, dp)))
            log.info("Telegram bot ishga tushdi: @%s", me.username)
    else:
        log.warning("BOT_TOKEN berilmagan: faqat API ishlaydi")
    try:
        yield
    finally:
        for t in tasks:
            t.cancel()
        for t in tasks:
            with contextlib.suppress(BaseException):
                await t
        if app.state.bot is not None:
            await app.state.bot.session.close()
        await dispose_db()


app = FastAPI(title="YaraGuard AI", version="1.1.0", lifespan=lifespan)
# Mobil ilova (Capacitor WebView, origin https://localhost) Bearer token bilan murojaat qiladi — cookie yo'q.
app.add_middleware(CORSMiddleware, allow_origins=["*"], allow_methods=["GET", "POST"],
                   allow_headers=["Authorization", "Content-Type"])
app.include_router(app_router)

# Android TWA (PWABuilder APK) uchun Digital Asset Links: ilova tepasidagi manzil satrini yashiradi.
ASSETLINKS = Path(__file__).resolve().parent.parent / "assetlinks.json"


@app.get("/.well-known/assetlinks.json", include_in_schema=False)
async def assetlinks():
    if not ASSETLINKS.is_file():
        raise HTTPException(404)
    return JSONResponse(json.loads(ASSETLINKS.read_text(encoding="utf-8")))


# Veb-ilova (PWA): https://<server>/app/ — telefonda "Bosh ekranga qo'shish" yoki PWABuilder orqali APK.
WEBAPP_DIR = Path(__file__).resolve().parent.parent / "webapp"
if WEBAPP_DIR.is_dir():
    app.mount("/app", StaticFiles(directory=WEBAPP_DIR, html=True), name="webapp")


async def get_session():
    async with get_sessionmaker()() as s:
        yield s


@app.get("/")
async def root():
    return {"service": "YaraGuard AI", "status": "ok"}


@app.get("/health")
async def health():
    return {"ok": True}


@app.post("/api/measure")
async def measure(batch: BatchIn, background: BackgroundTasks,
                  authorization: str = Header(default=""),
                  session: AsyncSession = Depends(get_session)):
    token = authorization.removeprefix("Bearer ").strip()
    dev = await device_by_token(session, token)
    if dev is None:
        raise HTTPException(status_code=401, detail="Noto'g'ri qurilma tokeni")
    st = get_settings()
    accepted, alerts, interval = await ingest(session, dev, batch, st)
    bot = app.state.bot
    if alerts and bot is not None:
        from .bot import notify_alerts
        background.add_task(notify_alerts, bot, dev.id, dev.name, alerts)
    if accepted and bot is not None:
        from .bot import notify_live
        background.add_task(notify_live, bot, dev.id)
    log.info("qurilma %s: %d/%d qabul, %d ogohlantirish, interval %d s",
             dev.id, accepted, len(batch.readings), len(alerts), interval)
    return {"ok": True, "accepted": accepted, "interval_s": interval,
            "alerts": [{"kind": a.kind, "level": a.level, "message": a.message} for a in alerts]}
