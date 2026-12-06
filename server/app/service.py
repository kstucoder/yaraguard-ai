"""Biznes mantiq: o'lchovlarni qabul qilish, tahlil, ogohlantirishlarni saqlash."""
from __future__ import annotations

from datetime import datetime, timedelta

from pydantic import BaseModel, Field
from sqlalchemy import and_, desc, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from .analysis import Finding, Point, analyze
from .config import Settings
from .db import Alert, Device, Measurement, Subscriber, hash_token, utcnow


# ------------------------- Qurilmadan keladigan ma'lumot -------------------------
class ReadingIn(BaseModel):
    age_s: int = Field(ge=0, le=7 * 24 * 3600)
    skin_c: float | None = Field(default=None, ge=-40, le=125)
    air_c: float | None = Field(default=None, ge=-40, le=125)
    rh: float | None = Field(default=None, ge=0, le=100)
    electrode_ohm: float | None = Field(default=None, ge=0)
    electrode_state: int = Field(default=-1, ge=-1, le=3)
    battery_mv: int | None = Field(default=None, ge=0, le=6000)


class BatchIn(BaseModel):
    fw: str | None = Field(default=None, max_length=16)
    boot: int | None = None
    dropped: int | None = None
    send_fail: int | None = None
    rssi: int | None = None
    readings: list[ReadingIn] = Field(min_length=1, max_length=500)


# ------------------------- Qurilmalar -------------------------
async def device_by_token(session: AsyncSession, token: str) -> Device | None:
    if not token or len(token) < 16:
        return None
    return await session.scalar(select(Device).where(Device.token_hash == hash_token(token)))


async def subscribers_of(session: AsyncSession, device_id: int) -> list[int]:
    rows = await session.scalars(select(Subscriber.chat_id).where(Subscriber.device_id == device_id))
    return list(rows)


async def devices_of_chat(session: AsyncSession, chat_id: int) -> list[Device]:
    rows = await session.scalars(
        select(Device).join(Subscriber, Subscriber.device_id == Device.id).where(Subscriber.chat_id == chat_id)
        .order_by(Device.id))
    return list(rows)


# ------------------------- O'lchovlar -------------------------
async def load_points(session: AsyncSession, device_id: int, hours: float = 26) -> list[Point]:
    since = utcnow() - timedelta(hours=hours)
    rows = await session.scalars(
        select(Measurement).where(and_(Measurement.device_id == device_id, Measurement.measured_at >= since))
        .order_by(Measurement.measured_at))
    return [Point(m.measured_at, m.skin_c, m.air_c, m.rh, m.electrode_ohm, m.electrode_state) for m in rows]


async def last_point(session: AsyncSession, device_id: int) -> Point | None:
    m = await session.scalar(select(Measurement).where(Measurement.device_id == device_id)
                             .order_by(desc(Measurement.measured_at)).limit(1))
    if m is None:
        return None
    return Point(m.measured_at, m.skin_c, m.air_c, m.rh, m.electrode_ohm, m.electrode_state)


async def _is_duplicate(session: AsyncSession, device_id: int, t: datetime, r: ReadingIn) -> bool:
    """Qurilma javobni ololmay qayta yuborgan bo'lsa, bir xil yozuv ikki marta saqlanmasin."""
    q = select(func.count()).select_from(Measurement).where(and_(
        Measurement.device_id == device_id,
        Measurement.measured_at >= t - timedelta(seconds=30),
        Measurement.measured_at <= t + timedelta(seconds=30),
        Measurement.electrode_state == r.electrode_state,
        (Measurement.skin_c == r.skin_c) if r.skin_c is not None else Measurement.skin_c.is_(None),
        (Measurement.rh == r.rh) if r.rh is not None else Measurement.rh.is_(None),
    ))
    return (await session.scalar(q)) > 0


async def ingest(session: AsyncSession, dev: Device, batch: BatchIn, s: Settings,
                 now: datetime | None = None) -> tuple[int, list[Alert], int]:
    """Qaytaradi: (qabul qilingan soni, yangi ogohlantirishlar, keyingi interval_s)."""
    now = now or utcnow()
    accepted = 0
    last_battery = None
    oldest_new = None
    for r in sorted(batch.readings, key=lambda x: -x.age_s):     # eskidan yangiga
        t = now - timedelta(seconds=r.age_s)
        if r.battery_mv:
            last_battery = r.battery_mv
        if await _is_duplicate(session, dev.id, t, r):
            continue
        oldest_new = t if oldest_new is None else min(oldest_new, t)
        session.add(Measurement(device_id=dev.id, measured_at=t, received_at=now, skin_c=r.skin_c,
                                air_c=r.air_c, rh=r.rh, electrode_ohm=r.electrode_ohm,
                                electrode_state=r.electrode_state))
        accepted += 1

    dev.last_seen = now
    dev.offline_notified = 0
    dev.fw, dev.rssi, dev.boot, dev.dropped = batch.fw, batch.rssi, batch.boot, batch.dropped
    if last_battery:
        dev.battery_mv = last_battery
    await session.flush()

    new_alerts: list[Alert] = []
    if accepted:
        points = await load_points(session, dev.id)
        findings = analyze(points, s, dev.battery_mv, new_from=oldest_new)
        new_alerts = await store_findings(session, dev.id, findings, s, now)
    await session.commit()

    active = await has_active_alert(session, dev.id, now)
    chosen = dev.interval_s if dev.interval_s else s.default_interval_s
    interval = min(chosen, s.alert_interval_s) if active else chosen
    return accepted, new_alerts, interval


# ------------------------- Ogohlantirishlar -------------------------
async def store_findings(session: AsyncSession, device_id: int, findings: list[Finding], s: Settings,
                         now: datetime) -> list[Alert]:
    """Bir xil turdagi ogohlantirish cooldown ichida takrorlanmaydi (faqat darajasi oshsa)."""
    out = []
    since = now - timedelta(minutes=s.alert_cooldown_min)
    for f in findings:
        prev = await session.scalar(
            select(Alert).where(and_(Alert.device_id == device_id, Alert.kind == f.kind, Alert.created_at >= since))
            .order_by(desc(Alert.created_at)).limit(1))
        if prev is not None and prev.level >= f.level and prev.message.split(" ")[:3] == f.message.split(" ")[:3]:
            continue
        a = Alert(device_id=device_id, kind=f.kind, level=f.level, message=f.message, created_at=now)
        session.add(a)
        out.append(a)
    await session.flush()
    return out


async def has_active_alert(session: AsyncSession, device_id: int, now: datetime) -> bool:
    """Oxirgi 30 daqiqada >= 2 darajali ogohlantirish bo'lsa -> qurilma tezroq o'lchaydi."""
    n = await session.scalar(select(func.count()).select_from(Alert).where(and_(
        Alert.device_id == device_id, Alert.level >= 2, Alert.created_at >= now - timedelta(minutes=30))))
    return (n or 0) > 0


async def recent_alerts(session: AsyncSession, device_id: int, limit: int = 10) -> list[Alert]:
    rows = await session.scalars(select(Alert).where(Alert.device_id == device_id)
                                 .order_by(desc(Alert.created_at)).limit(limit))
    return list(rows)
