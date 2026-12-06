"""Telegram bot (aiogram 3) — to'liq TUGMALAR bilan ishlaydi.

Foydalanuvchi buyruq yozishi shart emas:
- pastki menyu (reply keyboard): Holat, Grafik, AI maslahat, Ogohlantirishlar, Eksport, Qurilma ulash, Sozlamalar, Yordam
- tanlovlar (davr, izoh, tasdiq) — inline tugmalar
- qurilma ulash: tugma -> kodni yuborish, yoki QR/havola: t.me/<bot>?start=KOD (bosishning o'zi yetadi)
Eski buyruqlar (/holat va h.k.) ham ishlayveradi.
"""
from __future__ import annotations

import asyncio
import csv
import io
import logging
import re
from datetime import timedelta, timezone
from typing import Awaitable, Callable

from aiogram import Bot, Dispatcher, F, Router
from aiogram.filters import Command, CommandObject, CommandStart, StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (BotCommand, BufferedInputFile, CallbackQuery, InlineKeyboardButton,
                           InlineKeyboardMarkup, KeyboardButton, Message, ReplyKeyboardMarkup)
from sqlalchemy import and_, delete, select

from .advisor import RateLimiter, ask_openai, build_summary, get_ai_limiter
from .analysis import fill_last_valid, skin_baseline, status_text
from .charts import render_chart
from .config import get_settings
from .db import PAIR_ALPHABET, Alert, Device, Measurement, Subscriber, create_device, get_sessionmaker, utcnow
from .service import devices_of_chat, last_point, load_points, recent_alerts, subscribers_of

log = logging.getLogger("yaraguard.bot")
router = Router()

Answer = Callable[..., Awaitable]

LEVEL_ICON = {1: "ℹ️", 2: "⚠️", 3: "🚨"}
DISCLAIMER = "YaraGuard — monitoring vositasi, tashxis qo'ymaydi. Shikoyat bo'lsa shifokorga murojaat qiling."

# ------------------------------ Tugmalar ------------------------------
B_STATUS, B_CHART, B_AI = "📊 Holat", "📈 Grafik", "🤖 AI maslahat"
B_ALERTS, B_EXPORT = "🔔 Ogohlantirishlar", "📥 Eksport"
B_LINK, B_SETTINGS, B_HELP = "🔗 Qurilma ulash", "⚙️ Sozlamalar", "❓ Yordam"
B_ADD, B_DEVICES = "➕ Qurilma qo'shish", "📋 Qurilmalar"
B_APP = "📱 Ilova"
B_CANCEL = "✖️ Bekor qilish"


def main_kb(is_admin: bool = False) -> ReplyKeyboardMarkup:
    rows = [[KeyboardButton(text=B_STATUS), KeyboardButton(text=B_CHART)],
            [KeyboardButton(text=B_AI), KeyboardButton(text=B_ALERTS)],
            [KeyboardButton(text=B_EXPORT), KeyboardButton(text=B_LINK)],
            [KeyboardButton(text=B_APP), KeyboardButton(text=B_SETTINGS)],
            [KeyboardButton(text=B_HELP)]]
    if is_admin:
        rows.append([KeyboardButton(text=B_ADD), KeyboardButton(text=B_DEVICES)])
    return ReplyKeyboardMarkup(keyboard=rows, resize_keyboard=True, is_persistent=True)


CANCEL_KB = ReplyKeyboardMarkup(keyboard=[[KeyboardButton(text=B_CANCEL)]], resize_keyboard=True)


def ikb(*rows: list[tuple[str, str]]) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text=t, callback_data=d) for t, d in r] for r in rows])


CHART_IKB = ikb([("6 soat", "g:6"), ("24 soat", "g:24")], [("3 kun", "g:72"), ("7 kun", "g:168")])
EXPORT_IKB = ikb([("1 kun", "e:1"), ("7 kun", "e:7"), ("30 kun", "e:30")])
AI_IKB = ikb([("🤖 Maslahat olish", "ai:go")], [("✍️ Holatimni yozib maslahat olish", "ai:note")])
STATUS_IKB = ikb([("🤖 AI maslahat", "ai:go"), ("📈 Grafik", "g:24")])
INTERVALS = {1: 60, 3: 180, 5: 300, 10: 600}      # daqiqa -> soniya (qurilma 60–3600 s qabul qiladi)


def settings_ikb(live: bool, cur_min: int | None) -> InlineKeyboardMarkup:
    iv = [(("✅ " if cur_min == m else "") + f"{m} daq", f"iv:{m}") for m in INTERVALS]
    return ikb(iv,
               [(("🔔 Har o'lchov xabari: yoqiq (o'chirish)" if live else "🔕 Har o'lchov xabari: o'chiq (yoqish)"), "live:toggle")],
               [("🔗 Yana qurilma ulash", "link")], [("❌ Qurilmani uzish", "unlink:ask")])
APP_IKB = ikb([("🔄 Yangi kod", "app:code")], [("🔒 Barcha ilovalardan chiqish", "app:logout")])
UNLINK_CONFIRM = ikb([("Ha, uzilsin", "unlink:yes"), ("Yo'q", "unlink:no")])


class Flow(StatesGroup):
    link_code = State()
    ai_note = State()
    add_name = State()


HELP = (
    "<b>YaraGuard AI</b> — yara bog'lami ostini kuzatish.\n\n"
    f"{B_STATUS} — oxirgi o'lchov\n"
    f"{B_CHART} — harorat, namlik, bog'lam grafigi\n"
    f"{B_AI} — ma'lumotlar bo'yicha tushunarli maslahat\n"
    f"{B_ALERTS} — tizim ogohlantirishlari\n"
    f"{B_EXPORT} — o'lchovlar Excel (CSV) faylda\n"
    f"{B_LINK} — qurilmadagi 6 belgili kodni kiritish\n"
    f"{B_APP} — telefon ilovasiga kirish kodi\n"
    f"{B_SETTINGS} — qurilmani uzish\n\n"
    "Muhim o'zgarish bo'lsa, bot o'zi xabar yuboradi.\n\n"
    f"<i>{DISCLAIMER}</i>"
)

def _ai_limiter() -> RateLimiter:
    return get_ai_limiter(get_settings())


def _is_admin_id(uid: int | None) -> bool:
    return uid is not None and uid in get_settings().admins


def _kb_for(m: Message) -> ReplyKeyboardMarkup:
    return main_kb(_is_admin_id(m.from_user.id if m.from_user else None))


def _loc(t, tz):
    return t.replace(tzinfo=timezone.utc).astimezone(tz)


CODE_RE = re.compile(rf"^[{PAIR_ALPHABET}]{{6}}$")


def _norm_code(text: str | None) -> str:
    return re.sub(r"[\s\-]", "", (text or "")).upper()


# =============================== Asosiy amallar ===============================
async def do_link(chat_id: int, code: str, answer: Answer, kb) -> bool:
    async with get_sessionmaker()() as s:
        dev = await s.scalar(select(Device).where(Device.pair_code == code))
        if dev is None:
            await answer("Bunday kod topilmadi. Qurilmadagi 6 belgili kodni tekshirib, qayta yuboring.")
            return False
        exists = await s.scalar(select(Subscriber.id).where(
            and_(Subscriber.device_id == dev.id, Subscriber.chat_id == chat_id)))
        if not exists:
            s.add(Subscriber(device_id=dev.id, chat_id=chat_id))
            await s.commit()
    await answer(f"✅ <b>{dev.name}</b> ulandi. Muhim o'zgarishlar shu chatga keladi.\n"
                 f"Pastdagi tugmalardan foydalaning.", reply_markup=kb)
    return True


async def _need_device(chat_id: int, answer: Answer) -> list[Device] | None:
    async with get_sessionmaker()() as s:
        devs = await devices_of_chat(s, chat_id)
    if not devs:
        await answer(f"Hali qurilma ulanmagan. <b>{B_LINK}</b> tugmasini bosib, qurilmadagi kodni yuboring.")
        return None
    return devs


async def do_status(chat_id: int, answer: Answer) -> None:
    st = get_settings()
    devs = await _need_device(chat_id, answer)
    if not devs:
        return
    async with get_sessionmaker()() as s:
        for d in devs:
            pts = await load_points(s, d.id)
            last = pts[-1] if pts else await last_point(s, d.id)
            base = skin_baseline(pts, st) if pts else None
            last, stale = fill_last_valid(pts, last)
            txt = status_text(last, base, st.tz, d.battery_mv, d.last_seen, utcnow(), stale)
            seen = ""
            if d.last_seen and (utcnow() - d.last_seen) > timedelta(minutes=st.offline_after_min):
                seen = f"\n📡 Aloqa yo'q: oxirgi marta {_loc(d.last_seen, st.tz):%d.%m %H:%M}"
            await answer(f"<b>{d.name}</b>\n{txt}{seen}", reply_markup=STATUS_IKB if last else None)


async def do_chart(chat_id: int, hours: int, answer: Answer, answer_photo: Answer) -> None:
    st = get_settings()
    hours = max(1, min(168, hours))
    devs = await _need_device(chat_id, answer)
    if not devs:
        return
    async with get_sessionmaker()() as s:
        for d in devs:
            pts = await load_points(s, d.id, hours=max(hours, 26))
            base = skin_baseline(pts, st)
            if pts:
                pts = [p for p in pts if p.t >= pts[-1].t - timedelta(hours=hours)]
            label = f"{hours} soat" if hours < 48 else f"{hours // 24} kun"
            png = await asyncio.to_thread(render_chart, pts, st.tz, f"{d.name} — oxirgi {label}", base)
            await answer_photo(BufferedInputFile(png, filename="grafik.png"), caption=f"{d.name}: {len(pts)} ta o'lchov")


async def do_alerts(chat_id: int, answer: Answer) -> None:
    st = get_settings()
    devs = await _need_device(chat_id, answer)
    if not devs:
        return
    async with get_sessionmaker()() as s:
        for d in devs:
            al = await recent_alerts(s, d.id, 10)
            if not al:
                await answer(f"<b>{d.name}</b>: ogohlantirishlar yo'q ✅")
                continue
            lines = [f"{LEVEL_ICON.get(a.level, '')} {_loc(a.created_at, st.tz):%d.%m %H:%M} — {a.message}" for a in al]
            await answer(f"<b>{d.name}</b>\n" + "\n".join(lines))


async def do_export(chat_id: int, days: int, answer: Answer, answer_document: Answer) -> None:
    st = get_settings()
    days = max(1, min(90, days))
    devs = await _need_device(chat_id, answer)
    if not devs:
        return
    async with get_sessionmaker()() as s:
        for d in devs:
            rows = await s.scalars(select(Measurement).where(and_(
                Measurement.device_id == d.id, Measurement.measured_at >= utcnow() - timedelta(days=days)))
                .order_by(Measurement.measured_at))
            buf = io.StringIO()
            w = csv.writer(buf)
            w.writerow(["vaqt_mahalliy", "vaqt_utc", "teri_c", "havo_c", "namlik_pct", "elektrod_ohm", "elektrod_holat"])
            n = 0
            for r in rows:
                w.writerow([_loc(r.measured_at, st.tz).strftime("%Y-%m-%d %H:%M:%S"),
                            r.measured_at.strftime("%Y-%m-%d %H:%M:%S"), r.skin_c, r.air_c, r.rh,
                            r.electrode_ohm, r.electrode_state])
                n += 1
            data = buf.getvalue().encode("utf-8-sig")            # Excel uchun BOM
            await answer_document(BufferedInputFile(data, filename=f"yaraguard_{d.id}_{days}kun.csv"),
                                  caption=f"{d.name}: {n} ta o'lchov, {days} kun")


async def do_ai(chat_id: int, answer: Answer, note: str | None) -> None:
    st = get_settings()
    if not st.openai_api_key:
        await answer("🤖 AI maslahat hali sozlanmagan (serverda OPENAI_API_KEY yo'q).")
        return
    devs = await _need_device(chat_id, answer)
    if not devs:
        return
    wait = _ai_limiter().check(chat_id)
    if wait == -1:
        await answer("Bugungi AI maslahatlar limiti tugadi. Ertaga qayta urinib ko'ring.")
        return
    if wait > 0:
        await answer(f"Iltimos, {wait} soniyadan keyin qayta so'rang.")
        return
    jobs = []
    async with get_sessionmaker()() as s:
        for d in devs:
            pts = await load_points(s, d.id)
            al = [a.message for a in await recent_alerts(s, d.id, 5)
                  if a.created_at >= utcnow() - timedelta(hours=24)]
            jobs.append((d.name, pts, d.battery_mv, al))
    await answer("⏳ Ma'lumotlar tahlil qilinmoqda...")
    for name, pts, bat, al in jobs:
        if not pts:
            await answer(f"<b>{name}</b>: oxirgi 26 soatda ma'lumot yo'q, maslahat berib bo'lmaydi.")
            continue
        try:
            text = await ask_openai(build_summary(pts, st, bat, al, note), st)
        except Exception as e:
            log.warning("AI maslahat xatosi: %s", e)
            await answer("AI xizmatiga ulanib bo'lmadi. Birozdan keyin qayta urinib ko'ring.")
            continue
        text = text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
        await answer(f"🤖 <b>AI maslahat — {name}</b>\n\n{text}\n\n<i>{DISCLAIMER}</i>")


async def do_unlink(chat_id: int, answer: Answer) -> None:
    async with get_sessionmaker()() as s:
        res = await s.execute(delete(Subscriber).where(Subscriber.chat_id == chat_id))
        await s.commit()
    await answer("Qurilma uzildi. Qayta ulash uchun: " + B_LINK if res.rowcount else "Bu chatga ulangan qurilma yo'q.")


def make_qr_png(url: str, label: str) -> bytes:
    """Qurilmaga yopishtiriladigan QR yorliq (skanerlansa bot ochilib, qurilma avtomatik ulanadi)."""
    import qrcode
    from PIL import Image, ImageDraw

    qr = qrcode.QRCode(border=2, box_size=10, error_correction=qrcode.constants.ERROR_CORRECT_M)
    qr.add_data(url)
    qr.make(fit=True)
    img = qr.make_image(fill_color="black", back_color="white").convert("RGB")
    w, h = img.size
    canvas = Image.new("RGB", (w, h + 60), "white")
    canvas.paste(img, (0, 0))
    d = ImageDraw.Draw(canvas)
    d.text((w // 2, h + 20), f"YaraGuard  |  kod: {label}", fill="black", anchor="mm")
    buf = io.BytesIO()
    canvas.save(buf, format="PNG")
    return buf.getvalue()


async def do_add_device(name: str, answer: Answer, bot_username: str | None,
                        answer_photo: Answer | None = None) -> None:
    async with get_sessionmaker()() as s:
        dev, token = await create_device(s, name)
    url = f"https://t.me/{bot_username}?start={dev.pair_code}" if bot_username else ""
    link = f"\nUlash havolasi: {url}" if url else ""
    await answer(
        f"✅ Qurilma yaratildi: <b>{dev.name}</b> (id {dev.id})\n\n"
        f"🔑 Qurilma tokeni — sozlash portaliga kiriting (faqat bir marta ko'rsatiladi):\n<code>{token}</code>\n\n"
        f"🔗 Ulash kodi (bemor/shifokor botda kiritadi): <code>{dev.pair_code}</code>{link}")
    if url and answer_photo is not None:
        try:
            png = make_qr_png(url, dev.pair_code)
            await answer_photo(BufferedInputFile(png, filename=f"yaraguard_qr_{dev.pair_code}.png"),
                               caption="QR yorliq: qurilmaga yopishtiring. Skanerlansa qurilma o'zi ulanadi.")
        except Exception as e:
            log.warning("QR: %s", e)


async def do_devices(answer: Answer) -> None:
    st = get_settings()
    async with get_sessionmaker()() as s:
        devs = list(await s.scalars(select(Device).order_by(Device.id)))
        lines = []
        for d in devs:
            subs = len(await subscribers_of(s, d.id))
            seen = _loc(d.last_seen, st.tz).strftime("%d.%m %H:%M") if d.last_seen else "—"
            lines.append(f"{d.id}. <b>{d.name}</b> kod <code>{d.pair_code}</code> | oxirgi: {seen} | "
                         f"FW {d.fw or '—'} | RSSI {d.rssi if d.rssi is not None else '—'} | obunachi {subs}")
    await answer("\n".join(lines) if lines else f"Qurilmalar yo'q. {B_ADD} tugmasini bosing.")


async def do_app_code(chat_id: int, answer: Answer) -> None:
    from .appapi import LOGIN_CODE_TTL_MIN, create_login_code
    async with get_sessionmaker()() as s:
        code = await create_login_code(s, chat_id)
    st = get_settings()
    dl = ""
    if st.app_web_url:
        dl += f"\n\n🌐 Telefonda oching: {st.app_web_url}\n(Chrome menyusi → «Bosh ekranga qo'shish» — ilova kabi ishlaydi)"
    if st.app_download_url:
        dl += f"\n⬇️ APK: {st.app_download_url}"
    await answer(f"📱 <b>YaraGuard ilovasi</b>\n\nIlovada shu kodni kiriting:\n<code>{code[:4]}-{code[4:]}</code>\n\n"
                 f"Kod {LOGIN_CODE_TTL_MIN} daqiqa amal qiladi va bir marta ishlatiladi. "
                 f"Ilova shu chatga ulangan qurilmalarni ko'rsatadi.{dl}", reply_markup=APP_IKB)


# =============================== /start va bekor qilish ===============================
@router.message(CommandStart())
async def on_start(m: Message, command: CommandObject, state: FSMContext) -> None:
    await state.clear()
    code = _norm_code(command.args)
    if code and CODE_RE.match(code):                       # t.me/bot?start=KOD havolasi
        await do_link(m.chat.id, code, m.answer, _kb_for(m))
        return
    await m.answer(HELP, reply_markup=_kb_for(m))


@router.message(Command("yordam", "help"))
@router.message(F.text == B_HELP)
async def on_help(m: Message, state: FSMContext) -> None:
    await state.clear()
    await m.answer(HELP, reply_markup=_kb_for(m))


@router.message(F.text == B_CANCEL)
@router.message(Command("bekor"))
async def on_cancel(m: Message, state: FSMContext) -> None:
    await state.clear()
    await m.answer("Bekor qilindi.", reply_markup=_kb_for(m))


# =============================== Qurilma ulash ===============================
@router.message(F.text == B_LINK)
async def on_link_btn(m: Message, state: FSMContext) -> None:
    await state.set_state(Flow.link_code)
    await m.answer("Qurilma qutisidagi yoki shifokor bergan <b>6 belgili kodni</b> yuboring (masalan: <code>AB3K7Q</code>).",
                   reply_markup=CANCEL_KB)


@router.callback_query(F.data == "link")
async def on_link_cb(c: CallbackQuery, state: FSMContext) -> None:
    await c.answer()
    await state.set_state(Flow.link_code)
    await c.message.answer("6 belgili kodni yuboring:", reply_markup=CANCEL_KB)


@router.message(StateFilter(Flow.link_code), F.text)
async def on_link_code(m: Message, state: FSMContext) -> None:
    code = _norm_code(m.text)
    if not CODE_RE.match(code):
        await m.answer("Kod 6 belgidan iborat bo'lishi kerak (harf va raqam). Qayta yuboring yoki bekor qiling.")
        return
    if await do_link(m.chat.id, code, m.answer, _kb_for(m)):
        await state.clear()


@router.message(Command("ulash"))
async def cmd_link(m: Message, command: CommandObject, state: FSMContext) -> None:
    code = _norm_code(command.args)
    if not code:
        await on_link_btn(m, state)
        return
    await do_link(m.chat.id, code, m.answer, _kb_for(m))


# =============================== Holat / grafik / ogohlantirish / eksport ===============================
@router.message(F.text == B_STATUS)
@router.message(Command("holat"))
async def on_status(m: Message) -> None:
    await do_status(m.chat.id, m.answer)


@router.message(F.text == B_CHART)
async def on_chart_btn(m: Message) -> None:
    await m.answer("Qaysi davr uchun grafik?", reply_markup=CHART_IKB)


@router.message(Command("grafik"))
async def cmd_chart(m: Message, command: CommandObject) -> None:
    try:
        h = int((command.args or "24").strip())
    except ValueError:
        h = 24
    await do_chart(m.chat.id, h, m.answer, m.answer_photo)


@router.callback_query(F.data.startswith("g:"))
async def on_chart_cb(c: CallbackQuery) -> None:
    await c.answer("Grafik tayyorlanmoqda...")
    await do_chart(c.message.chat.id, int(c.data[2:]), c.message.answer, c.message.answer_photo)


@router.message(F.text == B_ALERTS)
@router.message(Command("ogohlantirishlar"))
async def on_alerts(m: Message) -> None:
    await do_alerts(m.chat.id, m.answer)


@router.message(F.text == B_EXPORT)
async def on_export_btn(m: Message) -> None:
    await m.answer("Qancha davr ma'lumotini yuklab olasiz? (Excel bilan ochiladi)", reply_markup=EXPORT_IKB)


@router.message(Command("eksport"))
async def cmd_export(m: Message, command: CommandObject) -> None:
    try:
        d = int((command.args or "7").strip())
    except ValueError:
        d = 7
    await do_export(m.chat.id, d, m.answer, m.answer_document)


@router.callback_query(F.data.startswith("e:"))
async def on_export_cb(c: CallbackQuery) -> None:
    await c.answer("Fayl tayyorlanmoqda...")
    await do_export(c.message.chat.id, int(c.data[2:]), c.message.answer, c.message.answer_document)


# =============================== AI maslahat ===============================
@router.message(F.text == B_AI)
async def on_ai_btn(m: Message) -> None:
    await m.answer("🤖 AI oxirgi o'lchovlaringizni tahlil qilib, tushunarli maslahat beradi.\n"
                   "Xohlasangiz, o'zingizni qanday his qilayotganingizni ham yozing (og'riq, qizarish, isitma...).",
                   reply_markup=AI_IKB)


@router.callback_query(F.data == "ai:go")
async def on_ai_go(c: CallbackQuery) -> None:
    await c.answer()
    await do_ai(c.message.chat.id, c.message.answer, None)


@router.callback_query(F.data == "ai:note")
async def on_ai_note_cb(c: CallbackQuery, state: FSMContext) -> None:
    await c.answer()
    await state.set_state(Flow.ai_note)
    await c.message.answer("Holatingizni bir-ikki gap bilan yozing (ism va shaxsiy ma'lumot yozmang):",
                           reply_markup=CANCEL_KB)


@router.message(StateFilter(Flow.ai_note), F.text)
async def on_ai_note(m: Message, state: FSMContext) -> None:
    await state.clear()
    await m.answer("Qabul qilindi.", reply_markup=_kb_for(m))
    await do_ai(m.chat.id, m.answer, m.text.strip()[:300])


@router.message(Command("maslahat"))
async def cmd_ai(m: Message, command: CommandObject) -> None:
    await do_ai(m.chat.id, m.answer, (command.args or "").strip() or None)


# =============================== Sozlamalar ===============================
@router.message(F.text == B_APP)
@router.message(Command("ilova"))
async def on_app(m: Message) -> None:
    await do_app_code(m.chat.id, m.answer)


@router.callback_query(F.data == "app:code")
async def on_app_code_cb(c: CallbackQuery) -> None:
    await c.answer()
    await do_app_code(c.message.chat.id, c.message.answer)


@router.callback_query(F.data == "app:logout")
async def on_app_logout_cb(c: CallbackQuery) -> None:
    from .appapi import revoke_app_tokens
    async with get_sessionmaker()() as s:
        n = await revoke_app_tokens(s, c.message.chat.id)
    await c.answer()
    await c.message.answer(f"🔒 {n} ta ilova sessiyasi yopildi." if n else "Faol ilova sessiyasi yo'q.")


async def _settings_view(chat_id: int) -> tuple[str, InlineKeyboardMarkup]:
    st = get_settings()
    async with get_sessionmaker()() as s:
        devs = await devices_of_chat(s, chat_id)
        live = bool(await s.scalar(select(Subscriber.live).where(Subscriber.chat_id == chat_id).limit(1)))
    names = ", ".join(d.name for d in devs) if devs else "yo'q"
    cur = (devs[0].interval_s or st.default_interval_s) if devs else None
    cur_min = round(cur / 60) if cur else None
    txt = (f"⚙️ Ulangan qurilma: <b>{names}</b>\n"
           f"⏱ O'lchov oralig'i: <b>{cur_min} daqiqa</b>\n"
           f"Qisqa oraliq batareyani tezroq kamaytiradi. Yangi interval qurilma keyingi marta ulanganda qo'llanadi."
           if devs else f"⚙️ Ulangan qurilma: <b>{names}</b>")
    return txt, settings_ikb(live, cur_min)


@router.message(F.text == B_SETTINGS)
async def on_settings(m: Message) -> None:
    txt, kb = await _settings_view(m.chat.id)
    await m.answer(txt, reply_markup=kb)


@router.callback_query(F.data.startswith("iv:"))
async def on_interval(c: CallbackQuery) -> None:
    mins = int(c.data[3:])
    if mins not in INTERVALS:
        await c.answer()
        return
    async with get_sessionmaker()() as s:
        devs = await devices_of_chat(s, c.message.chat.id)
        if not devs:
            await c.answer("Avval qurilma ulang", show_alert=True)
            return
        for d in devs:
            d.interval_s = INTERVALS[mins]
            s.add(d)
        await s.commit()
    await c.answer(f"Interval: {mins} daqiqa")
    txt, kb = await _settings_view(c.message.chat.id)
    await c.message.edit_text(txt, reply_markup=kb)


@router.callback_query(F.data == "live:toggle")
async def on_live_toggle(c: CallbackQuery) -> None:
    async with get_sessionmaker()() as s:
        subs = list(await s.scalars(select(Subscriber).where(Subscriber.chat_id == c.message.chat.id)))
        if not subs:
            await c.answer("Avval qurilma ulang", show_alert=True)
            return
        new = not bool(subs[0].live)
        for sub in subs:
            sub.live = new
        await s.commit()
    await c.answer("Yoqildi" if new else "O'chirildi")
    txt, kb = await _settings_view(c.message.chat.id)
    await c.message.edit_text(txt, reply_markup=kb)


@router.callback_query(F.data == "unlink:ask")
async def on_unlink_ask(c: CallbackQuery) -> None:
    await c.answer()
    await c.message.answer("Qurilmani bu chatdan uzasizmi? Ogohlantirishlar kelmay qoladi.", reply_markup=UNLINK_CONFIRM)


@router.callback_query(F.data == "unlink:yes")
async def on_unlink_yes(c: CallbackQuery) -> None:
    await c.answer()
    await do_unlink(c.message.chat.id, c.message.answer)


@router.callback_query(F.data == "unlink:no")
async def on_unlink_no(c: CallbackQuery) -> None:
    await c.answer("Bekor qilindi")


@router.message(Command("uzish"))
async def cmd_unlink(m: Message) -> None:
    await do_unlink(m.chat.id, m.answer)


# =============================== Admin ===============================
@router.message(F.text == B_ADD)
@router.message(Command("qurilma_qosh"))
async def on_add_btn(m: Message, state: FSMContext, command: CommandObject | None = None) -> None:
    if not _is_admin_id(m.from_user.id if m.from_user else None):
        await m.answer("Bu amal faqat admin uchun.")
        return
    name = (command.args or "").strip() if command else ""
    if name:
        await do_add_device(name, m.answer, await _bot_username(m), m.answer_photo)
        return
    await state.set_state(Flow.add_name)
    await m.answer("Yangi qurilma nomini yozing (masalan: <i>Palata 3 — 1</i>). Bemorning to'liq ismini yozmaslik tavsiya etiladi.",
                   reply_markup=CANCEL_KB)


@router.message(StateFilter(Flow.add_name), F.text)
async def on_add_name(m: Message, state: FSMContext) -> None:
    await state.clear()
    if not _is_admin_id(m.from_user.id if m.from_user else None):
        return
    await do_add_device(m.text.strip()[:64], lambda *a, **k: m.answer(*a, **{"reply_markup": _kb_for(m), **k}),
                        await _bot_username(m), m.answer_photo)


@router.message(F.text == B_DEVICES)
@router.message(Command("qurilmalar"))
async def on_devices(m: Message) -> None:
    if not _is_admin_id(m.from_user.id if m.from_user else None):
        await m.answer("Bu amal faqat admin uchun.")
        return
    await do_devices(m.answer)


_bot_name_cache: dict[str, str] = {}


async def _bot_username(m: Message) -> str | None:
    try:
        if "u" not in _bot_name_cache:
            _bot_name_cache["u"] = (await m.bot.get_me()).username
        return _bot_name_cache["u"]
    except Exception:
        return None


# =============================== Boshqa matn ===============================
@router.message(F.text)
async def fallback(m: Message) -> None:
    code = _norm_code(m.text)
    if CODE_RE.match(code):                                # kodni tugmasiz yuborgan bo'lsa ham ulanadi
        await do_link(m.chat.id, code, m.answer, _kb_for(m))
        return
    await m.answer("Pastdagi tugmalardan birini tanlang 👇", reply_markup=_kb_for(m))


# =============================== Ogohlantirish yuborish ===============================
async def notify_live(bot: Bot, device_id: int) -> None:
    """Har yangi o'lchovda 'Har o'lchov xabari' yoqilgan obunachilarga qisqa Holat yuboradi."""
    st = get_settings()
    async with get_sessionmaker()() as s:
        chats = list(await s.scalars(select(Subscriber.chat_id).where(
            and_(Subscriber.device_id == device_id, Subscriber.live.is_(True)))))
        if not chats:
            return
        dev = await s.get(Device, device_id)
        pts = await load_points(s, device_id)
        last = pts[-1] if pts else None
        if last is None or dev is None:
            return
        base = skin_baseline(pts, st)
        last, stale = fill_last_valid(pts, last)
        txt = f"<b>{dev.name}</b>\n" + status_text(last, base, st.tz, dev.battery_mv, dev.last_seen, utcnow(), stale)
    for chat in chats:
        try:
            await bot.send_message(chat, txt, disable_notification=True)
        except Exception as e:
            log.warning("live %s: %s", chat, e)


async def notify_alerts(bot: Bot, device_id: int, device_name: str, alerts: list[Alert]) -> None:
    if not alerts:
        return
    async with get_sessionmaker()() as s:
        chats = await subscribers_of(s, device_id)
    text = f"<b>{device_name}</b>\n" + "\n".join(f"{LEVEL_ICON.get(a.level, '')} {a.message}" for a in alerts)
    if any(a.level >= 2 for a in alerts):
        text += f"\n\n<i>{DISCLAIMER}</i>"
    markup = STATUS_IKB if any(a.level >= 2 for a in alerts) else None
    for chat in chats:
        try:
            await bot.send_message(chat, text, reply_markup=markup)
        except Exception as e:                       # bloklangan chat va h.k.
            log.warning("send_message %s: %s", chat, e)


async def offline_watchdog(bot: Bot, period_s: int = 300) -> None:
    """Qurilmadan uzoq vaqt ma'lumot kelmasa, bir marta xabar beradi."""
    st = get_settings()
    while True:
        try:
            limit = utcnow() - timedelta(minutes=st.offline_after_min)
            async with get_sessionmaker()() as s:
                devs = list(await s.scalars(select(Device).where(and_(
                    Device.last_seen.is_not(None), Device.last_seen < limit, Device.offline_notified == 0))))
                for d in devs:
                    d.offline_notified = 1
                    a = Alert(device_id=d.id, kind="aloqa", level=1,
                              message=f"Qurilmadan {st.offline_after_min} daqiqadan beri ma'lumot kelmayapti "
                                      f"(Wi-Fi, batareya yoki kalitni tekshiring).")
                    s.add(a)
                    await s.commit()
                    await notify_alerts(bot, d.id, d.name, [a])
        except Exception as e:
            log.exception("watchdog: %s", e)
        await asyncio.sleep(period_s)


# Telegram "Menu" tugmasida ko'rinadigan qisqa ro'yxat (asosiy ish — pastki tugmalar)
BOT_COMMANDS = [
    BotCommand(command="start", description="Bosh menyu"),
    BotCommand(command="yordam", description="Yordam"),
]


def build_dispatcher() -> Dispatcher:
    dp = Dispatcher()                               # FSM uchun MemoryStorage (bitta server nusxasi)
    dp.include_router(router)
    return dp
