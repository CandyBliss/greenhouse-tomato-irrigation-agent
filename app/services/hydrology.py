"""FAO-56 Penman-Monteith ET0 and root-zone water balance driven by NASA POWER weather data."""

from __future__ import annotations

import json
import math
from datetime import datetime
from functools import lru_cache
from pathlib import Path

from app.core.models import GrowthStage, SiteProfile

ROOT = Path(__file__).resolve().parents[2]
WEATHER_PATH = ROOT / "data" / "weather" / "zhoukou_2025_daily.jsonl"
LATITUDE_DEG = 33.63
ELEVATION_M = 51.52

# FAO-56 Table 12 single crop coefficient (Kc) for tomato.
TOMATO_KC: dict[GrowthStage, float] = {
    GrowthStage.SEEDLING: 0.60,
    GrowthStage.VEGETATIVE: 0.60,
    GrowthStage.FLOWERING: 1.15,
    GrowthStage.FRUIT_SET: 1.15,
    GrowthStage.FRUIT_FILLING: 1.15,
    GrowthStage.HARVEST: 0.80,
}


@lru_cache(maxsize=1)
def load_weather_index() -> dict[str, dict]:
    """Load the re-fetched NASA POWER daily weather series indexed by YYYY-MM-DD."""
    if not WEATHER_PATH.exists():
        return {}
    index: dict[str, dict] = {}
    with WEATHER_PATH.open("r", encoding="utf-8") as handle:
        for line in handle:
            if line.strip():
                row = json.loads(line)
                index[row["date"]] = row
    return index


def _weather_for_day(dt: datetime) -> dict:
    """Resolve a 2025 NASA POWER daily record for the given simulation date."""
    index = load_weather_index()
    key = f"2025-{dt.month:02d}-{dt.day:02d}"
    if key in index:
        return index[key]
    # Fallback to June 1st (typical tomato fruit-filling day) if leap day or file missing.
    return index.get(
        "2025-06-01",
        {
            "date": "2025-06-01",
            "T2M": 23.5,
            "T2M_MAX": 29.8,
            "T2M_MIN": 17.6,
            "RH2M": 62.0,
            "WS2M": 2.1,
            "ALLSKY_SFC_SW_DWN": 20.5,
        },
    )


def _es_kpa(temp_c: float) -> float:
    return 0.6108 * math.exp((17.27 * temp_c) / (temp_c + 237.3))


def fao56_penman_monteith_et0(weather: dict, *, doy: int = 152) -> float:
    """Compute reference evapotranspiration ET0 (mm/day) via FAO-56 Eq. 6."""
    t_max = float(weather["T2M_MAX"])
    t_min = float(weather["T2M_MIN"])
    t_mean = float(weather.get("T2M", (t_max + t_min) / 2))
    rh = max(5.0, min(100.0, float(weather["RH2M"])))
    u2 = max(0.2, float(weather["WS2M"]))
    rs = max(0.5, float(weather["ALLSKY_SFC_SW_DWN"]))

    es = (_es_kpa(t_max) + _es_kpa(t_min)) / 2
    ea = es * (rh / 100.0)
    delta = (4098.0 * _es_kpa(t_mean)) / ((t_mean + 237.3) ** 2)

    pressure = 101.3 * (((293.0 - 0.0065 * ELEVATION_M) / 293.0) ** 5.26)
    gamma = 0.000665 * pressure

    # Extraterrestrial radiation Ra (FAO-56 Eq. 21-25) for clear-sky Rso & net longwave Rnl.
    phi = math.radians(LATITUDE_DEG)
    dr = 1.0 + 0.033 * math.cos(2.0 * math.pi * doy / 365.0)
    decl = 0.409 * math.sin(2.0 * math.pi * doy / 365.0 - 1.39)
    ws = math.acos(max(-1.0, min(1.0, -math.tan(phi) * math.tan(decl))))
    ra = (24.0 * 60.0 / math.pi) * 0.0820 * dr * (
        ws * math.sin(phi) * math.sin(decl) + math.cos(phi) * math.cos(decl) * math.sin(ws)
    )
    rso = (0.75 + 2e-5 * ELEVATION_M) * ra
    rns = (1.0 - 0.23) * rs
    sigma = 4.903e-9
    rs_ratio = min(1.0, rs / max(0.1, rso))
    rnl = (
        sigma
        * ((((t_max + 273.16) ** 4) + ((t_min + 273.16) ** 4)) / 2.0)
        * (0.34 - 0.14 * math.sqrt(max(0.0, ea)))
        * (1.35 * rs_ratio - 0.35)
    )
    rn = rns - rnl

    num = 0.408 * delta * rn + gamma * (900.0 / (t_mean + 273.0)) * u2 * max(0.0, es - ea)
    den = delta + gamma * (1.0 + 0.34 * u2)
    return max(0.1, round(num / den, 4))


def diurnal_weight(hour_of_day: float) -> float:
    """Normalized 24-hour diurnal curve (integral over 24h = 24, peaking at 14:00)."""
    return max(0.15, 1.0 + 0.75 * math.sin(2.0 * math.pi * (hour_of_day - 8.0) / 24.0))


def daily_etc_mm(profile: SiteProfile, dt: datetime) -> float:
    """Compute crop evapotranspiration ETc = Kc * ET0 (mm/day) for the profile and date."""
    weather = _weather_for_day(dt)
    doy = dt.timetuple().tm_yday
    et0 = fao56_penman_monteith_et0(weather, doy=doy)
    kc = TOMATO_KC.get(profile.crop.growth_stage, 1.15)
    return et0 * kc


def step_vwc_loss(profile: SiteProfile, dt: datetime, minutes: int) -> float:
    """Compute volumetric water content loss over `minutes` via FAO-56 root-zone water balance."""
    etc_day = daily_etc_mm(profile, dt)
    daily_vwc_drop = etc_day / (1000.0 * profile.crop.root_depth_m)
    hour_of_day = dt.hour + dt.minute / 60.0
    return daily_vwc_drop * (minutes / 1440.0) * diurnal_weight(hour_of_day)


def expected_vwc_drop(profile: SiteProfile, start: datetime, end: datetime, *, step_min: int = 30) -> float:
    """Expected volumetric water loss between two instants from FAO-56 ETc (no irrigation, no rain)."""
    if end <= start:
        return 0.0
    total = 0.0
    cur = start
    from datetime import timedelta

    while cur < end:
        span = min(step_min, max(1, int((end - cur).total_seconds() // 60)))
        total += step_vwc_loss(profile, cur, span)
        cur += timedelta(minutes=span)
    return total


def weather_et_summary(profile: SiteProfile, start: datetime, end: datetime) -> list[dict]:
    """Per-day NASA POWER weather and FAO-56 ET0/ETc evidence for the given window."""
    from datetime import timedelta

    days: list[dict] = []
    day = start.replace(hour=0, minute=0, second=0, microsecond=0)
    kc = TOMATO_KC.get(profile.crop.growth_stage, 1.15)
    while day <= end:
        weather = _weather_for_day(day)
        et0 = fao56_penman_monteith_et0(weather, doy=day.timetuple().tm_yday)
        days.append(
            {
                "date": day.strftime("%Y-%m-%d"),
                "weather_source": "NASA POWER Daily (2025 same calendar day)",
                "t_max_c": weather["T2M_MAX"],
                "t_min_c": weather["T2M_MIN"],
                "rh_pct": weather["RH2M"],
                "wind_2m_ms": weather["WS2M"],
                "solar_mj_m2_day": weather["ALLSKY_SFC_SW_DWN"],
                "et0_mm_day": round(et0, 3),
                "kc": kc,
                "etc_mm_day": round(et0 * kc, 3),
                "expected_vwc_drop_per_day": round(et0 * kc / (1000.0 * profile.crop.root_depth_m), 5),
            }
        )
        day += timedelta(days=1)
    return days


def weather_forecast_48h(dt: datetime) -> list[dict]:
    """Return the next 48 hours (2 days) of NASA POWER daily weather for agronomic planning."""
    from datetime import timedelta

    out: list[dict] = []
    for offset in (1, 2):
        day = dt + timedelta(days=offset)
        w = _weather_for_day(day)
        out.append(
            {
                "date": day.strftime("%Y-%m-%d"),
                "t_max_c": w["T2M_MAX"],
                "t_min_c": w["T2M_MIN"],
                "rh_pct": w["RH2M"],
                "precip_mm": w.get("PRECTOTCORR", 0.0),
                "solar_mj_m2_day": w["ALLSKY_SFC_SW_DWN"],
            }
        )
    return out


def period_water_balance(profile: SiteProfile, end: datetime, days: int = 7) -> dict:
    """Aggregate cumulative FAO-56 ET0 and ETc (mm) over the past `days` days."""
    from datetime import timedelta

    days = max(1, min(30, int(days)))
    kc = TOMATO_KC.get(profile.crop.growth_stage, 1.15)
    et0_sum = 0.0
    etc_sum = 0.0
    for offset in range(days):
        day = end - timedelta(days=offset)
        w = _weather_for_day(day)
        et0 = fao56_penman_monteith_et0(w, doy=day.timetuple().tm_yday)
        et0_sum += et0
        etc_sum += et0 * kc
    return {
        "days": days,
        "kc": kc,
        "cumulative_et0_mm": round(et0_sum, 2),
        "cumulative_etc_mm": round(etc_sum, 2),
    }
