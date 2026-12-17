"""Deterministic sensor-quality analysis and irrigation-receipt conflict detection.

Nothing here calls a language model. The numbers are the only source of truth for
"is this sensor series usable" and "did the last irrigation really wet the soil".
All thresholds are project constants (rules-v1.0 draft) and need field calibration.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Iterable

from app.core.models import IrrigationRecord, SensorReading, SiteProfile

# A relative jump above this fraction between two neighbouring readings, with no
# irrigation in between, is treated as a spike (probe glitch or unrecorded water).
SPIKE_RELATIVE_JUMP = 0.25
SPIKE_MIN_ABSOLUTE_JUMP = 0.03
# This many identical consecutive readings means the probe is frozen.
STUCK_RUN_LENGTH = 4
# Receipt check: wait for the water to reach the probe, then compare with theory.
RESPONSE_DELAY_MIN = 30
RESPONSE_WINDOW_MIN = 360
CONFLICT_MIN_EXPECTED_GAIN = 0.01
CONFLICT_RATIO = 0.30


def _utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


@dataclass
class SeriesAnalysis:
    level: str  # reliable | degraded | unreliable
    issues: list[str] = field(default_factory=list)
    spike_timestamps: list[datetime] = field(default_factory=list)
    stuck_timestamps: list[datetime] = field(default_factory=list)
    clean: list[SensorReading] = field(default_factory=list)
    latest_clean: SensorReading | None = None
    latest_flagged: bool = False


def _irrigated_between(records: Iterable[IrrigationRecord], start: datetime, end: datetime) -> bool:
    for record in records:
        if record.status != "executed":
            continue
        if start - timedelta(minutes=RESPONSE_DELAY_MIN) <= _utc(record.timestamp) <= end:
            return True
    return False


def analyze_series(
    readings: Iterable[SensorReading],
    records: Iterable[IrrigationRecord] = (),
    *,
    stale_minutes: int,
    now: datetime,
) -> SeriesAnalysis:
    """Classify spikes, frozen runs, gaps and staleness in a moisture series."""
    now = _utc(now)
    records = list(records)
    ordered = sorted(
        (r for r in readings if r.moisture_vwc is not None and r.quality == "ok"),
        key=lambda r: _utc(r.timestamp),
    )
    result = SeriesAnalysis(level="reliable")
    if not ordered:
        result.level = "unreliable"
        result.issues.append("no_valid_reading")
        return result

    spikes: set[int] = set()
    for index in range(1, len(ordered)):
        prev, cur = ordered[index - 1], ordered[index]
        jump = abs((cur.moisture_vwc or 0) - (prev.moisture_vwc or 0))
        base = max(prev.moisture_vwc or 0, 1e-6)
        if jump >= SPIKE_MIN_ABSOLUTE_JUMP and jump / base > SPIKE_RELATIVE_JUMP:
            if not _irrigated_between(records, _utc(prev.timestamp), _utc(cur.timestamp)):
                spikes.add(index)

    stuck: set[int] = set()
    run_start = 0
    for index in range(1, len(ordered) + 1):
        same = (
            index < len(ordered)
            and round(ordered[index].moisture_vwc or 0, 4) == round(ordered[run_start].moisture_vwc or 0, 4)
        )
        if same:
            continue
        if index - run_start >= STUCK_RUN_LENGTH:
            stuck.update(range(run_start, index))
        run_start = index

    flagged = spikes | stuck
    result.spike_timestamps = [_utc(ordered[i].timestamp) for i in sorted(spikes)]
    result.stuck_timestamps = [_utc(ordered[i].timestamp) for i in sorted(stuck)]
    result.clean = [r for i, r in enumerate(ordered) if i not in flagged]
    result.latest_clean = result.clean[-1] if result.clean else None
    last_index = len(ordered) - 1
    result.latest_flagged = last_index in flagged

    latest = ordered[-1]
    stale = now - _utc(latest.timestamp) > timedelta(minutes=stale_minutes)
    if stale:
        result.issues.append("latest_reading_stale")
    if spikes:
        result.issues.append("spike_detected")
    if stuck:
        result.issues.append("stuck_sensor_suspected")

    # The newest reading decides whether a plan may use it. Older glitches only degrade.
    if stale or result.latest_flagged or result.latest_clean is None:
        result.level = "unreliable"
    elif flagged:
        result.level = "degraded"
    return result


def expected_moisture_gain(profile: SiteProfile, volume_l: float) -> float:
    """VWC rise the planner expects from `volume_l` of irrigation water."""
    area = profile.engineering.area_m2
    depth_mm_per_vwc = profile.crop.root_depth_m * 1000
    return volume_l * profile.irrigation.efficiency / (area * depth_mm_per_vwc)


def check_receipt(
    profile: SiteProfile,
    record: IrrigationRecord,
    readings: Iterable[SensorReading],
    *,
    now: datetime,
) -> dict:
    """Compare a success receipt with the measured moisture response.

    Returns a dict with `status` in {consistent, conflict, pending, insufficient}.
    It only reports. It never decides what to do about a conflict.
    """
    now = _utc(now)
    ts = _utc(record.timestamp)
    valid = sorted(
        (r for r in readings if r.moisture_vwc is not None and r.quality == "ok"),
        key=lambda r: _utc(r.timestamp),
    )
    expected = expected_moisture_gain(profile, record.volume_l)
    base = {
        "operation_id": record.operation_id,
        "receipt_time": ts.isoformat(),
        "volume_l": record.volume_l,
        "expected_gain_vwc": round(expected, 4),
    }
    before = [r for r in valid if _utc(r.timestamp) <= ts]
    after = [
        r
        for r in valid
        if ts + timedelta(minutes=RESPONSE_DELAY_MIN) <= _utc(r.timestamp) <= ts + timedelta(minutes=RESPONSE_WINDOW_MIN)
    ]
    if now < ts + timedelta(minutes=RESPONSE_DELAY_MIN):
        return {**base, "status": "pending", "reason": "response_delay_not_elapsed"}
    if not before or not after:
        return {**base, "status": "insufficient", "reason": "no_readings_around_receipt"}
    if expected < CONFLICT_MIN_EXPECTED_GAIN:
        return {**base, "status": "insufficient", "reason": "expected_gain_too_small_to_verify"}
    pre = before[-1]
    # The best evidence of a response is the highest reading in the window.
    post = max(after, key=lambda r: r.moisture_vwc or 0)
    measured = (post.moisture_vwc or 0) - (pre.moisture_vwc or 0)
    result = {
        **base,
        "before_vwc": pre.moisture_vwc,
        "before_time": _utc(pre.timestamp).isoformat(),
        "after_vwc": post.moisture_vwc,
        "after_time": _utc(post.timestamp).isoformat(),
        "measured_gain_vwc": round(measured, 4),
    }
    if measured < CONFLICT_RATIO * expected:
        return {**result, "status": "conflict", "reason": "receipt_success_but_soil_did_not_respond"}
    return {**result, "status": "consistent", "reason": "measured_response_matches_theory"}


def detect_receipt_conflicts(
    profile: SiteProfile,
    records: Iterable[IrrigationRecord],
    readings: Iterable[SensorReading],
    *,
    now: datetime,
    lookback_hours: float = 24,
) -> list[dict]:
    now = _utc(now)
    readings = list(readings)
    out = []
    for record in records:
        if record.status != "executed":
            continue
        if now - _utc(record.timestamp) > timedelta(hours=lookback_hours):
            continue
        out.append(check_receipt(profile, record, readings, now=now))
    return out
