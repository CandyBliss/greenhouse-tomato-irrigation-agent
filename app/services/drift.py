"""Residual drift detection: measured moisture decay vs FAO-56 expected ETc depletion.

Spike, frozen-run and stale checks only catch loud faults. A probe that slowly drifts, a
half-blocked emitter or a small leak leaves every reading plausible and every step small.
The only reliable witness is physics: between irrigations the root zone must dry at roughly
ETc / (1000 * Zr) per day. If the sensor says otherwise for hours, either the sensor or the
water balance is wrong, and an irrigation decision built on that reading is not trustworthy.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Iterable

from app.core.models import IrrigationRecord, SensorReading, SiteProfile
from app.services.analysis import analyze_series
from app.services.hydrology import expected_vwc_drop

MIN_WINDOW_HOURS = 8.0
MAX_WINDOW_HOURS = 24.0
POST_IRRIGATION_SETTLE_MIN = 90  # irrigation water reaches the probe over 60 min; add margin
MIN_EXPECTED_DROP = 0.004  # below this the residual is lost in sensor noise
SIGNIFICANT_DEVIATION = 0.5  # |ratio - 1| at or above this: act (pause)
MILD_DEVIATION = 0.25  # |ratio - 1| at or above this: warn and verify


def _utc(value: datetime) -> datetime:
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)


@dataclass
class DriftResult:
    status: str  # insufficient_window | consistent | mild_deviation | significant_deviation
    window_hours: float = 0.0
    window_start: datetime | None = None
    window_end: datetime | None = None
    measured_drop: float | None = None
    expected_drop: float | None = None
    ratio: float | None = None
    residual: float | None = None
    direction: str | None = None  # slower_than_expected | faster_than_expected | rising
    hypotheses: list[str] = field(default_factory=list)
    reason: str = ""


def _mean(values: list[float]) -> float:
    return sum(values) / len(values)


def diagnose_drift(
    profile: SiteProfile,
    readings: Iterable[SensorReading],
    records: Iterable[IrrigationRecord],
    *,
    now: datetime,
    stale_minutes: int,
) -> DriftResult:
    now = _utc(now)
    records = list(records)
    series = analyze_series(readings, records, stale_minutes=stale_minutes, now=now)
    clean = sorted(series.clean, key=lambda r: _utc(r.timestamp))
    if len(clean) < 6:
        return DriftResult("insufficient_window", reason="有效读数不足 6 条，无法做趋势残差检验")

    end = _utc(clean[-1].timestamp)
    start_floor = end - timedelta(hours=MAX_WINDOW_HOURS)
    for rec in records:
        if rec.status != "executed":
            continue
        settled = _utc(rec.timestamp) + timedelta(minutes=POST_IRRIGATION_SETTLE_MIN)
        if settled > start_floor and _utc(rec.timestamp) <= end:
            start_floor = settled
    window = [r for r in clean if _utc(r.timestamp) >= start_floor]
    if len(window) < 6:
        return DriftResult("insufficient_window", reason="最近一次灌溉后的稳定窗口内读数不足")
    start = _utc(window[0].timestamp)
    hours = (end - start).total_seconds() / 3600
    if hours < MIN_WINDOW_HOURS:
        return DriftResult(
            "insufficient_window",
            window_hours=round(hours, 2),
            reason=f"灌后稳定窗口只有 {hours:.1f} 小时，小于 {MIN_WINDOW_HOURS:g} 小时，不做漂移判定",
        )

    head = _mean([r.moisture_vwc or 0.0 for r in window[:3]])
    tail = _mean([r.moisture_vwc or 0.0 for r in window[-3:]])
    measured = head - tail
    expected = expected_vwc_drop(profile, start, end)
    result = DriftResult(
        "consistent",
        window_hours=round(hours, 2),
        window_start=start,
        window_end=end,
        measured_drop=round(measured, 4),
        expected_drop=round(expected, 4),
    )
    if expected < MIN_EXPECTED_DROP:
        result.status = "insufficient_window"
        result.reason = "预期失水量过小，残差淹没在传感器噪声里，不做判定"
        return result

    ratio = measured / expected
    result.ratio = round(ratio, 3)
    result.residual = round(measured - expected, 4)
    deviation = abs(ratio - 1.0)
    if deviation >= SIGNIFICANT_DEVIATION:
        result.status = "significant_deviation"
    elif deviation >= MILD_DEVIATION:
        result.status = "mild_deviation"
    if result.status == "consistent":
        result.reason = "实测失水与 FAO-56 预期一致"
        return result

    if ratio < 0:
        result.direction = "rising"
    elif ratio < 1:
        result.direction = "slower_than_expected"
    else:
        result.direction = "faster_than_expected"
    if result.direction in ("rising", "slower_than_expected"):
        result.hypotheses = [
            "探头零点或增益缓慢漂移（读数偏高，掩盖真实缺水）",
            "滴灌支管渗漏或滴头半堵塞造成局部持续供水",
            "探头周围积水或盐分变化干扰电容读数",
        ]
    else:
        result.hypotheses = [
            "探头缓慢向下漂移（读数偏低）",
            "管道渗漏使根区水分向下流失",
            "实际蒸散高于气象估算（通风或辐射异常）",
        ]
    result.reason = (
        f"{hours:.1f} 小时内实测下降 {measured:.4f}，FAO-56 预期下降 {expected:.4f}，"
        f"实测/预期 = {ratio:.2f}"
    )
    return result
