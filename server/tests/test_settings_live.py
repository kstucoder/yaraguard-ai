"""Botdan interval tanlash va 'har o'lchov xabari' (Telegramsiz)."""
import asyncio
from types import SimpleNamespace as NS

from sqlalchemy import select

from app import bot as B
from app.db import Device, Subscriber, create_device, get_sessionmaker, init_db, utcnow
from app.db import Measurement


class Cb:
    def __init__(self, data, chat):
        self.data, self.message = data, NS(chat=NS(id=chat), edits=[])
        self.answers = []

        async def edit_text(t, **k):
            self.message.edits.append(t)
        self.message.edit_text = edit_text

    async def answer(self, *a, **k):
        self.answers.append(a)


class FakeBot:
    def __init__(self):
        self.sent = []

    async def send_message(self, chat, text, **k):
        self.sent.append((chat, text))


async def _flow():
    await init_db()
    async with get_sessionmaker()() as s:
        dev, _ = await create_device(s, "Interval sinov")
        s.add(Subscriber(device_id=dev.id, chat_id=77))
        await s.commit()
        dev_id = dev.id

    c = Cb("iv:3", 77)
    await B.on_interval(c)
    async with get_sessionmaker()() as s:
        assert (await s.get(Device, dev_id)).interval_s == 180
    assert "3 daqiqa" in c.message.edits[-1]

    c = Cb("iv:99", 77)                       # ruxsat etilmagan qiymat e'tiborsiz
    await B.on_interval(c)
    async with get_sessionmaker()() as s:
        assert (await s.get(Device, dev_id)).interval_s == 180

    # har o'lchov xabari: avval o'chiq -> yuborilmaydi
    async with get_sessionmaker()() as s:
        s.add(Measurement(device_id=dev_id, measured_at=utcnow(), skin_c=33.5, air_c=31.0, rh=60, electrode_state=0))
        await s.commit()
    fb = FakeBot()
    await B.notify_live(fb, dev_id)
    assert fb.sent == []

    await B.on_live_toggle(Cb("live:toggle", 77))
    await B.notify_live(fb, dev_id)
    assert len(fb.sent) == 1 and "33.5" in fb.sent[0][1] and fb.sent[0][0] == 77

    await B.on_live_toggle(Cb("live:toggle", 77))          # qayta o'chirildi
    fb2 = FakeBot()
    await B.notify_live(fb2, dev_id)
    assert fb2.sent == []


def test_settings_and_live():
    asyncio.run(_flow())


def test_interval_returned_to_device():
    from fastapi.testclient import TestClient
    from app.main import app
    from tools.simulate_device import make_readings

    with TestClient(app) as c:
        async def mk():
            async with get_sessionmaker()() as s:
                d, tok = await create_device(s, "Iv API")
                d.interval_s = 180
                s.add(d)
                await s.commit()
                return tok
        tok = c.portal.call(mk)
        r = c.post("/api/measure", json={"readings": make_readings(2, 300, "normal")},
                   headers={"Authorization": f"Bearer {tok}"})
        assert r.json()["interval_s"] == 180


def test_status_fills_last_valid():
    from datetime import timedelta, timezone
    from zoneinfo import ZoneInfo
    from app.analysis import Point, fill_last_valid, status_text

    t0 = utcnow()
    good = Point(t0 - timedelta(minutes=10), 33.4, 30.1, 62.0, None, 0)
    bad = Point(t0, 33.6, None, None, None, 0)
    p, stale = fill_last_valid([good, bad], bad)
    assert p.rh == 62.0 and p.air_c == 30.1 and round(stale["air"]) == 10 and "skin" not in stale
    txt = status_text(p, None, ZoneInfo("Asia/Tashkent"), 3950, t0, t0, stale)
    assert "—" not in txt and "62 %" in txt and "oxirgisi, 10 daq oldin" in txt

    # umuman to'g'ri qiymat bo'lmasa — "—" qoladi (soxta qiymat o'ylab topilmaydi)
    p2, st2 = fill_last_valid([bad], bad)
    assert p2.rh is None and st2 == {}
    assert "Namlik: —" in status_text(p2, None, ZoneInfo("Asia/Tashkent"), None, t0, t0, st2)

    # oddiy holatda o'zgarish yo'q
    p3, st3 = fill_last_valid([good], good)
    assert p3 == good and st3 == {}


def test_ago_hozirgina():
    from app.analysis import _ago
    assert _ago(0) == "hozirgina" and _ago(0.4) == "hozirgina"
    assert _ago(10) == "10 daq oldin" and _ago(120) == "2.0 soat oldin"
