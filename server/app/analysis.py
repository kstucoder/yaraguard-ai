"""Tahlil: 1-bosqich — qoidalar + bemorga xos bazaviy chiziq + robust anomaliya (median/MAD).

Bu monitoring ogohlantirishlari, tashxis EMAS. Chegara qiymatlari klinik emas,
config.py da sozlanadi va sinov ma'lumotlari asosida tuzatiladi.
Keyingi bosqichlar (ma'lumot yig'ilgach): Isolation Forest / LSTM autoenkoder -> ansambl.
"""
from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from statistics import median
from typing import Sequence

from .config import Settings

EL_NAMES = {0: "quruq", 1: "nam", 2: "ho'l", 3: "juda ho'l", -1: "noma'lum"}


@dataclass
class Point:
    t: datetime
    skin_c: float | None
    air_c: float | None
    rh: float | None
    electrode_ohm: float | None
    electrode_state: int


@dataclass
class Finding:
    kind: str        # harorat | noodatiy | hollanish | namlik | datchik | sensor | batareya
    level: int       # 1 ma'lumot, 2 diqqat, 3 muhim
    message: str


def _vals(points: Sequence[Point], attr: str, t0: datetime, t1: datetime) -> list[float]:
    return [getattr(p, attr) for p in points if t0 <= p.t <= t1 and getattr(p, attr) is not None]


def skin_baseline(points: Sequence[Point], s: Settings) -> float | None:
    """Shaxsiy bazaviy chiziq: oxirgi 24 soat (eng oxirgi 1 soatsiz) teri haroratining medianasi."""
    if not points:
        return None
    t_last = points[-1].t
    vals = [v for v in _vals(points, "skin_c", t_last - timedelta(hours=24), t_last - timedelta(hours=1))
            if v >= s.skin_detached_below_c]
    return median(vals) if len(vals) >= 12 else None


def recent_skin(points: Sequence[Point], minutes: int = 30) -> float | None:
    if not points:
        return None
    t_last = points[-1].t
    vals = _vals(points, "skin_c", t_last - timedelta(minutes=minutes), t_last)
    return median(vals) if vals else None


def modified_z(values: Sequence[float], x: float) -> float | None:
    """Iglewicz–Hoaglin modified z-score: 0.6745 (x - median) / MAD."""
    if len(values) < 24:
        return None
    med = median(values)
    mad = median(abs(v - med) for v in values)
    if mad < 1e-6:
        return None
    return 0.6745 * (x - med) / mad


def analyze(points: Sequence[Point], s: Settings, battery_mv: int | None = None,
            new_from: datetime | None = None) -> list[Finding]:
    """points — vaqt bo'yicha o'sib boradigan tartibda (oxirgi 24+ soat).
    new_from — shu paketda kelgan eng eski o'lchov vaqti (bufer bilan kelgan holat o'zgarishlarini o'tkazib yubormaslik uchun)."""
    out: list[Finding] = []
    if not points:
        return out
    last = points[-1]
    prev = points[-2] if len(points) >= 2 else None

    # --- Teri harorati
    rs = recent_skin(points)
    if rs is not None and rs < s.skin_detached_below_c:
        out.append(Finding("datchik", 1,
                           f"Teri harorati past ({rs:.1f} °C): harorat datchigi teriga yaxshi "
                           f"tegmayotgan yoki qurilma tanadan ajralgan bo'lishi mumkin."))
    elif rs is not None:
        base = skin_baseline(points, s)
        rise_found = False
        if base is not None:
            rise = rs - base
            if rise >= s.temp_rise_high_c:
                out.append(Finding("harorat", 3,
                                   f"Teri harorati shaxsiy me'yoridan {rise:.1f} °C yuqori "
                                   f"({rs:.1f} °C, odatda {base:.1f} °C). Yarani shifokorga ko'rsatish tavsiya etiladi."))
                rise_found = True
            elif rise >= s.temp_rise_warn_c:
                out.append(Finding("harorat", 2,
                                   f"Teri harorati odatdagidan {rise:.1f} °C yuqori ({rs:.1f} °C, "
                                   f"odatda {base:.1f} °C). Kuzatishda davom eting."))
                rise_found = True
        if not rise_found and last.skin_c is not None:
            hist = _vals(points, "skin_c", last.t - timedelta(hours=24), last.t - timedelta(minutes=1))
            hist = [v for v in hist if v >= s.skin_detached_below_c]
            z = modified_z(hist, last.skin_c)
            if z is not None and abs(z) > s.zscore_limit:
                way = "ko'tarildi" if z > 0 else "pasaydi"
                out.append(Finding("noodatiy", 2,
                                   f"Teri harorati keskin {way}: {last.skin_c:.1f} °C "
                                   f"(oxirgi 24 soat uchun noodatiy, z={z:.1f})."))

    # --- Ho'llanish (holat o'zgarishi bo'yicha; paket ichidagi o'zgarishlar ham hisobga olinadi)
    if new_from is not None:
        new_pts = [p for p in points if p.t >= new_from]
        before = [p for p in points if p.t < new_from]
        st = max((p.electrode_state for p in new_pts), default=last.electrode_state)
        pst = before[-1].electrode_state if before else -1
    else:
        st = last.electrode_state
        pst = prev.electrode_state if prev else -1
    if st == 3 and pst < 3:
        out.append(Finding("hollanish", 3, "Bog'lam juda ho'l (ko'p suyuqlik). Bog'lamni almashtirish vaqti bo'lishi mumkin."))
    elif st == 2 and pst < 2:
        out.append(Finding("hollanish", 2, "Bog'lam ho'llandi. Bog'lam holatini tekshiring."))

    # --- Namlik to'yinishi (uzoq vaqt >= 95 %)
    win = timedelta(hours=s.rh_saturated_hours)
    rh_pts = [p for p in points if p.t >= last.t - win and p.rh is not None]
    if (len(rh_pts) >= 4 and rh_pts[0].t <= last.t - win * 0.9
            and all(p.rh >= s.rh_saturated for p in rh_pts)):
        out.append(Finding("namlik", 1,
                           f"Bog'lam ostida namlik {s.rh_saturated_hours:g} soatdan beri {s.rh_saturated:g} % dan yuqori."))

    # --- Sensor nosozligi (oxirgi 3 o'lchov)
    tail = list(points[-3:])
    if len(tail) == 3 and all(p.rh is None for p in tail):
        out.append(Finding("sensor", 1, "Namlik datchigi (DHT22) javob bermayapti."))
    if len(tail) == 3 and all(p.skin_c is None for p in tail):
        out.append(Finding("sensor", 1, "Harorat datchigi (NTC) uzilgan yoki noto'g'ri ulangan."))

    # --- Batareya
    if battery_mv is not None and 0 < battery_mv < s.battery_low_mv:
        out.append(Finding("batareya", 2, f"Batareya kam ({battery_mv / 1000:.2f} V). Qurilmani zaryadlang."))
    return out


def fill_last_valid(pts: list[Point], last: Point | None) -> tuple[Point | None, dict[str, float]]:
    """Oxirgi o'lchovda yo'q (datchik javob bermagan) ko'rsatkichlar o'rniga eng so'nggi to'g'ri qiymatni oladi.

    Qaytaradi: (to'ldirilgan nuqta, {"skin": yosh_daqiqa, "air": yosh_daqiqa}) — yosh faqat almashtirilganlar uchun.
    Namlik va havo harorati bitta DHT22 dan keladi, shuning uchun birga almashtiriladi.
    """
    stale: dict[str, float] = {}
    if last is None:
        return None, stale
    out = last
    if last.skin_c is None:
        prev = next((p for p in reversed(pts) if p.skin_c is not None), None)
        if prev is not None:
            out = replace(out, skin_c=prev.skin_c)
            stale["skin"] = (last.t - prev.t).total_seconds() / 60
    if last.rh is None:
        prev = next((p for p in reversed(pts) if p.rh is not None), None)
        if prev is not None:
            out = replace(out, rh=prev.rh, air_c=prev.air_c)
            stale["air"] = (last.t - prev.t).total_seconds() / 60
    return out, stale


def _ago(m: float) -> str:
    """Necha daqiqa oldin; 1 daqiqadan kam bo'lsa 'hozirgina'."""
    if round(m) < 1:
        return "hozirgina"
    if m < 90:
        return f"{m:.0f} daq oldin"
    return f"{m / 60:.1f} soat oldin"


def _old(stale: dict[str, float] | None, key: str) -> str:
    """Almashtirilgan (eski) qiymat uchun qisqa izoh."""
    if not stale or key not in stale:
        return ""
    m = stale[key]
    return f" · oxirgisi, {_ago(m)}"


def status_text(last: Point | None, base: float | None, tz, battery_mv: int | None,
                last_seen: datetime | None, now: datetime, stale: dict[str, float] | None = None) -> str:
    if last is None:
        return "Hali ma'lumot kelmagan."
    loc = last.t.replace(tzinfo=timezone.utc).astimezone(tz)
    age_min = (now - last.t).total_seconds() / 60
    lines = [f"🕒 O'lchov: {loc:%d.%m %H:%M} ({_ago(age_min).replace("daq oldin", "daqiqa oldin")})"]
    if last.skin_c is not None:
        extra = f" (odatda {base:.1f} °C)" if base is not None else ""
        lines.append(f"🌡 Teri harorati: {last.skin_c:.1f} °C{extra}{_old(stale, 'skin')}")
    else:
        lines.append("🌡 Teri harorati: —")
    if last.rh is not None:
        air = f", havo {last.air_c:.1f} °C" if last.air_c is not None else ""
        lines.append(f"💧 Bog'lam ostida namlik: {last.rh:.0f} %{air}{_old(stale, 'air')}")
    else:
        lines.append("💧 Namlik: —")
    el = EL_NAMES.get(last.electrode_state, "noma'lum")
    ohm = ""
    if last.electrode_ohm is not None:
        ohm = f" ({last.electrode_ohm / 1000:.0f} kΩ)" if last.electrode_ohm >= 1000 else f" ({last.electrode_ohm:.0f} Ω)"
    lines.append(f"🩹 Bog'lam: {el}{ohm}")
    if battery_mv:
        lines.append(f"🔋 Batareya: {battery_mv / 1000:.2f} V")
    return "\n".join(lines)
