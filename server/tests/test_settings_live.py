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
