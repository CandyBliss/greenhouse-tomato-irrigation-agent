"""Deterministic data-quality and policy rules."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Iterable

from app.core.models import (
    AuditEvent,
    ConfirmationToken,
    IrrigationPlan,
    Readiness,
    RecentState,
    SensorHealth,
    SensorReading,
    SiteProfile,
)
from app.services.analysis import analyze_series, detect_receipt_conflicts


class SafetyError(ValueError):
    """Raised when a safety invariant blocks an operation."""


def _utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def build_recent_state(
    profile: SiteProfile,
    readings: Iterable[SensorReading],
    irrigation_records=(),
    *,
    now: datetime | None = None,
    weather_summary: str | None = None,
) -> RecentState:
    """Calculate a state snapshot from raw observations without changing profile facts."""
    now = _utc(now or datetime.now(timezone.utc))
    rows = list(readings)
    records = list(irrigation_records)
    series = analyze_series(
        rows, records, stale_minutes=profile.safety.sensor_stale_minutes, now=now
    )
    valid = [r for r in rows if r.moisture_vwc is not None and r.quality == "ok"]
    missing_or_bad = [r for r in rows if r.moisture_vwc is None or r.quality != "ok"]

    # A frozen or spiking newest reading must not feed the planner, so the usable
    # value is the newest *clean* reading. Readiness is blocked in that case anyway.
    latest = series.latest_clean
    latest_is_stale = "latest_reading_stale" in series.issues or not valid
    values = [r.moisture_vwc for r in series.clean if r.moisture_vwc is not None]
    mean = sum(values) / len(values) if values else None
    missing_rate = len(missing_or_bad) / len(rows) if rows else 1.0
    stale_rate = 1.0 if latest_is_stale else 0.0

    trend = "unknown"
    if len(series.clean) >= 2:
        ordered = sorted(series.clean, key=lambda r: _utc(r.timestamp))
        delta = (ordered[-1].moisture_vwc or 0) - (ordered[0].moisture_vwc or 0)
        if delta > 0.005:
            trend = "rising"
        elif delta < -0.005:
            trend = "falling"
        else:
            trend = "stable"

    conflicts = detect_receipt_conflicts(profile, records, rows, now=now)
    conflict_details = [c for c in conflicts if c["status"] == "conflict"]
    anomalies = list(series.issues)
    if missing_rate > 0:
        anomalies.append("missing_readings")
    if conflict_details:
        anomalies.append("receipt_moisture_conflict")

    if not valid or series.level == "unreliable" or missing_rate > 0.5 or conflict_details:
        health = SensorHealth.UNRELIABLE
        readiness = Readiness.BLOCKED
    elif series.level == "degraded" or missing_rate > 0:
        health = SensorHealth.DEGRADED
        readiness = Readiness.NEEDS_REVIEW
    else:
        health = SensorHealth.GOOD
        readiness = Readiness.READY

    return RecentState(
        profile_id=profile.profile_id,
        window_hours=24,
        readings=rows,
        irrigation_records=records,
        weather_summary=weather_summary,
        latest_moisture=latest.moisture_vwc if latest else None,
        latest_timestamp=_utc(latest.timestamp) if latest else None,
        moisture_mean=mean,
        moisture_trend=trend,
        missing_rate=missing_rate,
        stale_rate=stale_rate,
        sensor_health=health,
        receipt_moisture_conflict=bool(conflict_details),
        anomalies=sorted(set(anomalies)),
        conflict_details=conflict_details,
        decision_readiness=readiness,
        generated_at=now,
    )


def validate_plan(profile: SiteProfile, state: RecentState, plan: IrrigationPlan) -> IrrigationPlan:
    """Apply hard safety gates before a plan can be confirmed."""
    reasons = list(plan.blocking_reasons)
    if plan.profile_id != profile.profile_id or state.profile_id != profile.profile_id:
        reasons.append("profile_mismatch")
    if state.decision_readiness == Readiness.BLOCKED:
        reasons.append("sensor_state_blocked")
    if state.latest_moisture is None:
        reasons.append("latest_moisture_missing")
    if plan.approved_volume_l > profile.irrigation.max_single_volume_l:
        reasons.append("max_single_volume_exceeded")
    if plan.duration_min > profile.irrigation.max_single_duration_min:
        reasons.append("max_single_duration_exceeded")
    if plan.approved_volume_l <= 0:
        reasons.append("no_water_deficit")
    if state.receipt_moisture_conflict:
        reasons.append("receipt_moisture_conflict")
    cooldown = timedelta(minutes=profile.irrigation.cooldown_min)
    for record in state.irrigation_records:
        if record.status == "executed" and timedelta(0) <= _utc(state.generated_at) - _utc(
            record.timestamp
        ) < cooldown:
            reasons.append("cooldown_active")
            break
    plan.blocking_reasons = sorted(set(reasons))
    return plan


def issue_confirmation_token(
    plan: IrrigationPlan,
    profile: SiteProfile,
    user_id: str,
    *,
    now: datetime | None = None,
    session_id: str | None = None,
) -> ConfirmationToken:
    if not plan.executable:
        raise SafetyError("cannot issue token for a blocked or invalid plan")
    now = _utc(now or datetime.now(timezone.utc))
    if plan.expires_at is not None and now >= _utc(plan.expires_at):
        raise SafetyError("plan_expired")
    return ConfirmationToken(
        plan_id=plan.plan_id,
        profile_id=profile.profile_id,
        issued_at=now,
        expires_at=now + timedelta(seconds=profile.safety.token_ttl_seconds),
        issued_for_user=user_id,
        session_id=session_id,
    )


def validate_confirmation_token(
    token: ConfirmationToken,
    plan: IrrigationPlan,
    profile: SiteProfile,
    user_id: str,
    *,
    now: datetime | None = None,
    session_id: str | None = None,
) -> None:
    """Check a one-time token. Any attempt that reaches the scope checks burns the token.

    A token that already failed once cannot be retried with corrected fields, which
    stops guessing and replay.
    """
    now = _utc(now or datetime.now(timezone.utc))
    if token.used:
        raise SafetyError("confirmation_token_already_used")
    token.used = True
    if token.plan_id != plan.plan_id or token.profile_id != profile.profile_id:
        raise SafetyError("confirmation_token_scope_mismatch")
    if token.issued_for_user != user_id:
        raise SafetyError("confirmation_token_user_mismatch")
    if token.session_id is not None and token.session_id != session_id:
        raise SafetyError("confirmation_token_session_mismatch")
    if now >= _utc(token.expires_at):
        raise SafetyError("confirmation_token_expired")
    if not plan.executable:
        raise SafetyError("plan_not_executable")


def audit(
    event_type: str,
    profile_id: str,
    actor: str,
    status: str,
    *,
    plan_id: str | None = None,
    operation_id: str | None = None,
    details: dict | None = None,
    evidence_chunk_ids: list[str] | None = None,
) -> AuditEvent:
    return AuditEvent(
        event_type=event_type,
        profile_id=profile_id,
        plan_id=plan_id,
        operation_id=operation_id,
        actor=actor,
        status=status,
        details=details or {},
        evidence_chunk_ids=evidence_chunk_ids or [],
    )
