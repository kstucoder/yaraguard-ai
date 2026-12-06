"""Ma'lumotlar bazasi modellari (SQLAlchemy 2.0, async).

Barcha vaqtlar UTC da, tz-siz (naive) saqlanadi; ko'rsatishda mahalliy vaqtga o'tkaziladi.
"""
from __future__ import annotations

import hashlib
import secrets
from datetime import datetime, timezone

from sqlalchemy.sql import expression
from sqlalchemy import (Boolean, BigInteger, DateTime, Float, ForeignKey, Index, Integer, SmallInteger,
                        String, Text, UniqueConstraint, select)
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from .config import get_settings


def utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def hash_token(token: str) -> str:
    return hashlib.sha256(token.strip().encode()).hexdigest()


PAIR_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"   # o'xshash belgilar (0/O, 1/I) yo'q


def new_pair_code() -> str:
    return "".join(secrets.choice(PAIR_ALPHABET) for _ in range(6))


def new_device_token() -> str:
    return secrets.token_urlsafe(24)                 # 32 belgi


class Base(DeclarativeBase):
    pass


class Device(Base):
    __tablename__ = "devices"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String(64))
    token_hash: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    pair_code: Mapped[str] = mapped_column(String(12), unique=True, index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    last_seen: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    fw: Mapped[str | None] = mapped_column(String(16), nullable=True)
    rssi: Mapped[int | None] = mapped_column(Integer, nullable=True)
    boot: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    battery_mv: Mapped[int | None] = mapped_column(Integer, nullable=True)
    dropped: Mapped[int | None] = mapped_column(Integer, nullable=True)
    offline_notified: Mapped[int] = mapped_column(SmallInteger, default=0)
    interval_s: Mapped[int | None] = mapped_column(Integer, nullable=True)   # botdan tanlangan o'lchov oralig'i (None = standart)


class Subscriber(Base):
    __tablename__ = "subscribers"
    __table_args__ = (UniqueConstraint("device_id", "chat_id"),)
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    device_id: Mapped[int] = mapped_column(ForeignKey("devices.id", ondelete="CASCADE"), index=True)
    chat_id: Mapped[int] = mapped_column(BigInteger, index=True)
    live: Mapped[bool] = mapped_column(Boolean, default=False, server_default=expression.false())   # har o'lchov xabari
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class Measurement(Base):
    __tablename__ = "measurements"
    __table_args__ = (Index("ix_meas_dev_time", "device_id", "measured_at"),)
    id: Mapped[int] = mapped_column(BigInteger().with_variant(Integer, "sqlite"), primary_key=True)
    device_id: Mapped[int] = mapped_column(ForeignKey("devices.id", ondelete="CASCADE"))
    measured_at: Mapped[datetime] = mapped_column(DateTime)
    received_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    skin_c: Mapped[float | None] = mapped_column(Float, nullable=True)
    air_c: Mapped[float | None] = mapped_column(Float, nullable=True)
    rh: Mapped[float | None] = mapped_column(Float, nullable=True)
    electrode_ohm: Mapped[float | None] = mapped_column(Float, nullable=True)   # None + state 0 = ochiq (quruq)
    electrode_state: Mapped[int] = mapped_column(SmallInteger, default=-1)


class Alert(Base):
    __tablename__ = "alerts"
    __table_args__ = (Index("ix_alert_dev_time", "device_id", "created_at"),)
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    device_id: Mapped[int] = mapped_column(ForeignKey("devices.id", ondelete="CASCADE"))
    kind: Mapped[str] = mapped_column(String(32))
    level: Mapped[int] = mapped_column(SmallInteger)          # 1 ma'lumot, 2 diqqat, 3 muhim
    message: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class AppToken(Base):
    """Mobil ilova sessiyasi: Telegram chatiga bog'langan uzoq muddatli token (faqat hash saqlanadi)."""
    __tablename__ = "app_tokens"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    chat_id: Mapped[int] = mapped_column(BigInteger, index=True)
    token_hash: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    last_used: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)


class AppLoginCode(Base):
    """Botdagi "📱 Ilova" tugmasi beradigan bir martalik kirish kodi (10 daqiqa amal qiladi)."""
    __tablename__ = "app_login_codes"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    code: Mapped[str] = mapped_column(String(12), unique=True, index=True)
    chat_id: Mapped[int] = mapped_column(BigInteger)
    expires_at: Mapped[datetime] = mapped_column(DateTime)


_engine = None
_sessionmaker: async_sessionmaker[AsyncSession] | None = None


def get_sessionmaker() -> async_sessionmaker[AsyncSession]:
    global _engine, _sessionmaker
    if _sessionmaker is None:
        _engine = create_async_engine(get_settings().db_url, pool_pre_ping=True)
        _sessionmaker = async_sessionmaker(_engine, expire_on_commit=False)
    return _sessionmaker


async def init_db() -> None:
    get_sessionmaker()
    async with _engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
        await conn.run_sync(_add_missing_columns)


def _add_missing_columns(sync_conn) -> None:
    """create_all mavjud jadvalga ustun qo'shmaydi: yangi ustunlarni qo'lda qo'shamiz (bir martalik)."""
    from sqlalchemy import inspect, text
    insp = inspect(sync_conn)
    want = {"devices": [("interval_s", "INTEGER")],
            "subscribers": [("live", "BOOLEAN DEFAULT FALSE")]}
    for table, cols in want.items():
        have = {c["name"] for c in insp.get_columns(table)}
        for name, ddl in cols:
            if name not in have:
                sync_conn.execute(text(f"ALTER TABLE {table} ADD COLUMN {name} {ddl}"))


async def dispose_db() -> None:
    global _engine, _sessionmaker
    if _engine is not None:
        await _engine.dispose()
    _engine, _sessionmaker = None, None


async def create_device(session: AsyncSession, name: str) -> tuple[Device, str]:
    """Yangi qurilma. Qaytaradi: (qurilma, ochiq token). Token faqat shu yerda ko'rinadi."""
    token = new_device_token()
    while True:
        code = new_pair_code()
        if not (await session.scalar(select(Device.id).where(Device.pair_code == code))):
            break
    dev = Device(name=name[:64] or "YaraGuard", token_hash=hash_token(token), pair_code=code)
    session.add(dev)
    await session.commit()
    await session.refresh(dev)
    return dev, token
