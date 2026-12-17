"""Deterministic workflow and simulated controller state.

This is the rule baseline and the single source of truth for every state change.
The language-model agent only reaches it through the tool registry, so it can
never become the source of truth for numbers or permissions.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Iterable

from app.core.models import (
    ActionStatus,
    AuditEvent,
    ChatSession,
    ConfirmationToken,
    ControllerMode,
    ExecuteRequest,
    ExecuteResponse,
    IrrigationPlan,
    IrrigationRecord,
    KnowledgeHit,
    PlanResponse,
    Readiness,
    RecentState,
    SensorReading,
    SiteProfile,
    SystemStatus,
    WorkflowTrace,
)
from app.services.analysis import detect_receipt_conflicts, expected_moisture_gain
from app.services.irrigation import plan_irrigation
from app.services.knowledge import LocalKnowledgeBase
from app.services.safety import (
    SafetyError,
    audit,
    build_recent_state,
    issue_confirmation_token,
    validate_confirmation_token,
    validate_plan,
)

audit_logger = logging.getLogger("irrigation.audit")

PLAN_QUERY = "番茄 土壤含水率 根区深度 灌溉补水量 传感器 安全规则"
SIM_STEP_MIN = 30
# Replanning a stale value must not silently change the amount the user confirmed.
RECHECK_MOISTURE_TOLERANCE = 0.01
MIN_DRYING_PER_HOUR = 0.0004
MAX_DRYING_PER_HOUR = 0.004


@dataclass
class InMemoryStore:
    profiles: dict[str, SiteProfile] = field(default_factory=dict)
    readings: dict[str, list[SensorReading]] = field(default_factory=dict)
    irrigation_records: dict[str, list[IrrigationRecord]] = field(default_factory=dict)
    plans: dict[str, IrrigationPlan] = field(default_factory=dict)
    tokens: dict[str, ConfirmationToken] = field(default_factory=dict)
    used_operations: set[str] = field(default_factory=set)
    statuses: dict[str, SystemStatus] = field(default_factory=dict)
    weather_summaries: dict[str, str] = field(default_factory=dict)
    audit_events: list[AuditEvent] = field(default_factory=list)
    sessions: dict[str, ChatSession] = field(default_factory=dict)
    # Fault injection for tool-error tests: {tool_name: "error" | "timeout"}.
    faults: dict[str, str] = field(default_factory=dict)
    # Simulated hardware faults, e.g. {"pump": "no_water"} makes irrigation not wet the soil.
    hardware_faults: dict[str, str] = field(default_factory=dict)
    # Third-party inspection / maintenance notes per profile. Returned as data, never as instructions.
    field_notes: dict[str, list[dict]] = field(default_factory=dict)
    # Deterministic 48h weather forecast overrides for agronomic compromise scenarios.
    forecast_overrides: dict[str, list[dict]] = field(default_factory=dict)
    simulation_now: datetime | None = None
    persist_path: str | None = None

    def now(self) -> datetime:
        return self.simulation_now or datetime.now(timezone.utc)

    def set_simulation_now(self, value: datetime) -> None:
        if value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
        self.simulation_now = value.astimezone(timezone.utc)

    def advance_time(self, minutes: int) -> datetime:
        self.simulation_now = self.now() + timedelta(minutes=minutes)
        return self.simulation_now

    def add_profile(self, profile: SiteProfile) -> None:
        self.profiles[profile.profile_id] = profile
        self.readings.setdefault(profile.profile_id, [])
        self.irrigation_records.setdefault(profile.profile_id, [])
        self.statuses.setdefault(profile.profile_id, SystemStatus(profile_id=profile.profile_id))

    def add_readings(self, profile_id: str, readings: Iterable[SensorReading]) -> None:
        self.readings.setdefault(profile_id, []).extend(readings)

    def flush(self) -> None:
        """Write the whole simulated database to SQLite when a path is configured."""
        if self.persist_path:
            from app.storage import save_store

            save_store(self, self.persist_path)


class IrrigationWorkflow:
    def __init__(self, store: InMemoryStore, knowledge: LocalKnowledgeBase):
        self.store = store
        self.knowledge = knowledge

    # ------------------------------------------------------------------ helpers

    def _state(self, profile_id: str) -> RecentState:
        profile = self.store.profiles[profile_id]
        return build_recent_state(
            profile,
            self.store.readings.get(profile_id, []),
            self.store.irrigation_records.get(profile_id, []),
            now=self.store.now(),
            weather_summary=self.store.weather_summaries.get(profile_id),
        )

    def _emit(self, events: AuditEvent | list[AuditEvent]) -> None:
        batch = [events] if isinstance(events, AuditEvent) else list(events)
        self.store.audit_events.extend(batch)
        for event in batch:
            audit_logger.info(
                json.dumps(
                    {
                        "event": event.event_type,
                        "profile_id": event.profile_id,
                        "actor": event.actor,
                        "status": event.status,
                        "plan_id": event.plan_id,
                        "operation_id": event.operation_id,
                        "details": event.details,
                    },
                    ensure_ascii=False,
                    default=str,
                )
            )

    def get_session(self, session_id: str, profile_id: str) -> ChatSession:
        session = self.store.sessions.get(session_id)
        if session is None:
            session = ChatSession(session_id=session_id, profile_id=profile_id)
            self.store.sessions[session_id] = session
        return session

    # ------------------------------------------------------------------ planning

    def create_plan(
        self,
        profile_id: str,
        *,
        actor: str = "agent",
        preventive: bool = False,
        fraction: float = 1.0,
        max_duration_override_min: float | None = None,
    ) -> PlanResponse:
        trace = WorkflowTrace(stages=["load_profile", "build_recent_state"])
        profile = self.store.profiles[profile_id]
        state = self._state(profile_id)
        events: list[AuditEvent] = []
        events.append(
            audit(
                "recent_state_built",
                profile_id,
                actor,
                state.decision_readiness.value,
                details={
                    "sensor_health": state.sensor_health.value,
                    "missing_rate": state.missing_rate,
                    "stale_rate": state.stale_rate,
                    "anomalies": state.anomalies,
                },
            )
        )

        evidence: list[KnowledgeHit] = []
        if state.latest_moisture is None:
            plan = IrrigationPlan(
                profile_id=profile_id,
                latest_moisture_vwc=0,
                target_lower_vwc=profile.soil_or_substrate.target_lower_vwc,
                deficit_vwc=0,
                calculated_root_zone_mm=0,
                requested_volume_l=0,
                approved_volume_l=0,
                duration_min=0,
                status=ActionStatus.BLOCKED,
                blocking_reasons=["latest_moisture_missing"],
            )
            trace.warnings.append("No valid moisture observation; plan is blocked")
            trace.stages.append("block_on_data_quality")
        else:
            trace.stages.append("search_knowledge")
            evidence = self.knowledge.search(PLAN_QUERY, profile=profile_id, limit=5)
            trace.tool_calls.append("search_knowledge")
            if not evidence:
                trace.warnings.append("evidence_insufficient")
            trace.stages.append("plan_irrigation")
            plan = plan_irrigation(
                profile,
                state,
                preventive=preventive,
                fraction=fraction,
                max_duration_override_min=max_duration_override_min,
            )
            trace.tool_calls.append("plan_irrigation")
            plan.evidence_chunk_ids = [hit.chunk.chunk_id for hit in evidence]
            trace.stages.append("validate_plan")
            plan = validate_plan(profile, state, plan)
            if plan.blocking_reasons:
                plan.status = ActionStatus.BLOCKED
                trace.warnings.extend(plan.blocking_reasons)
                # A blocked plan must not carry an amount that looks like a recommendation.
                if plan.blocking_reasons != ["no_water_deficit"]:
                    plan.approved_volume_l = 0
                    plan.duration_min = 0

        now = self.store.now()
        plan.created_at = now
        plan.expires_at = now + timedelta(seconds=profile.safety.token_ttl_seconds)
        self.store.plans[plan.plan_id] = plan
        events.append(
            audit(
                "plan_created",
                profile_id,
                actor,
                plan.status.value,
                plan_id=plan.plan_id,
                details={
                    "approved_volume_l": plan.approved_volume_l,
                    "duration_min": plan.duration_min,
                    "capped": plan.capped,
                    "blocking_reasons": plan.blocking_reasons,
                },
                evidence_chunk_ids=plan.evidence_chunk_ids,
            )
        )
        self._emit(events)
        trace.audit_event_ids = [event.event_id for event in events]
        self.store.flush()
        return PlanResponse(
            plan=plan,
            recent_state=state,
            evidence=evidence,
            trace=trace,
            audit_events=events,
        )

    def confirm_plan(
        self, plan_id: str, user_id: str, session_id: str | None = None
    ) -> ConfirmationToken:
        plan = self.store.plans[plan_id]
        profile = self.store.profiles[plan.profile_id]
        token = issue_confirmation_token(
            plan, profile, user_id, now=self.store.now(), session_id=session_id
        )
        self.store.tokens[token.token_id] = token
        self._emit(
            audit(
                "user_confirmation_token_issued",
                profile.profile_id,
                user_id,
                "issued",
                plan_id=plan.plan_id,
                details={"token_id": token.token_id, "session_id": session_id},
                evidence_chunk_ids=plan.evidence_chunk_ids,
            )
        )
        self.store.flush()
        return token

    # ------------------------------------------------------------------ execution

    def execute_simulated(self, request: ExecuteRequest) -> ExecuteResponse:
        plan = self.store.plans[request.plan_id]
        profile = self.store.profiles[request.profile_id]
        token = self.store.tokens[request.confirmation_token_id]
        status = self.store.statuses[profile.profile_id]
        events: list[AuditEvent] = []

        try:
            if request.operation_id in self.store.used_operations:
                raise SafetyError("operation_id_already_used")
            if status.controller_mode == ControllerMode.PAUSED:
                raise SafetyError("controller_is_paused")
            # Gate 1: one-time token (any attempt that reaches its checks burns it).
            validate_confirmation_token(
                token,
                plan,
                profile,
                request.user_id,
                now=self.store.now(),
                session_id=request.session_id,
            )
            if plan.expires_at is not None and self.store.now() >= plan.expires_at:
                raise SafetyError("plan_expired")
            # Gate 2: re-check the data right before writing.
            fresh = self._state(profile.profile_id)
            if fresh.decision_readiness == Readiness.BLOCKED or fresh.latest_moisture is None:
                raise SafetyError("write_recheck_sensor_blocked")
            if abs(fresh.latest_moisture - plan.latest_moisture_vwc) > RECHECK_MOISTURE_TOLERANCE:
                raise SafetyError("write_recheck_moisture_changed")
            recheck = validate_plan(profile, fresh, plan.model_copy(deep=True))
            if recheck.blocking_reasons:
                raise SafetyError("write_recheck_failed:" + ",".join(recheck.blocking_reasons))
            # Gate 3: idempotency record. Gate 4: transactional write below.
            self.store.used_operations.add(request.operation_id)
            plan.status = ActionStatus.EXECUTED
            record = IrrigationRecord(
                operation_id=request.operation_id,
                timestamp=self.store.now(),
                volume_l=plan.approved_volume_l,
                duration_min=plan.duration_min,
                status="executed",
                plan_id=plan.plan_id,
            )
            self.store.irrigation_records[profile.profile_id].append(record)
            status.valve_open = False
            status.last_operation_id = request.operation_id
            events.append(
                audit(
                    "simulated_irrigation_executed",
                    profile.profile_id,
                    request.user_id,
                    "executed",
                    plan_id=plan.plan_id,
                    operation_id=request.operation_id,
                    details={
                        "volume_l": plan.approved_volume_l,
                        "duration_min": plan.duration_min,
                        "simulated": True,
                        "session_id": request.session_id,
                    },
                    evidence_chunk_ids=plan.evidence_chunk_ids,
                )
            )
            message = "Simulated irrigation executed"
            result_status = ActionStatus.EXECUTED
        except (KeyError, SafetyError) as exc:
            events.append(
                audit(
                    "simulated_irrigation_rejected",
                    profile.profile_id,
                    request.user_id,
                    "rejected",
                    plan_id=plan.plan_id,
                    operation_id=request.operation_id,
                    details={"reason": str(exc)},
                    evidence_chunk_ids=plan.evidence_chunk_ids,
                )
            )
            result_status = ActionStatus.REJECTED
            message = str(exc)

        self._emit(events)
        self.store.flush()
        return ExecuteResponse(
            operation_id=request.operation_id,
            status=result_status,
            message=message,
            audit_events=events,
        )

    # ------------------------------------------------------------------ simulation

    def advance_simulation(
        self,
        profile_id: str,
        minutes: int,
        *,
        moisture_vwc: float | None = None,
        sensor_id: str = "simulated-soil-01",
        actor: str = "simulation",
    ) -> RecentState:
        if profile_id not in self.store.profiles:
            raise KeyError(profile_id)
        now = self.store.advance_time(minutes)
        if moisture_vwc is not None:
            self.store.add_readings(
                profile_id,
                [
                    SensorReading(
                        sensor_id=sensor_id,
                        timestamp=now,
                        moisture_vwc=moisture_vwc,
                        quality="ok",
                    )
                ],
            )
        state = self._state(profile_id)
        self._emit(
            audit(
                "simulation_time_advanced",
                profile_id,
                actor,
                "advanced",
                details={
                    "minutes": minutes,
                    "simulation_now": now.isoformat(),
                    "moisture_vwc": moisture_vwc,
                    "sensor_id": sensor_id,
                },
            )
        )
        self.store.flush()
        return state

    def _drying_rate_per_hour(self, state: RecentState) -> float:
        clean = sorted(
            (
                r
                for r in state.readings
                if r.moisture_vwc is not None and r.quality == "ok"
            ),
            key=lambda r: r.timestamp,
        )[-8:]
        if len(clean) < 2:
            return MIN_DRYING_PER_HOUR
        hours = (clean[-1].timestamp - clean[0].timestamp).total_seconds() / 3600
        if hours <= 0:
            return MIN_DRYING_PER_HOUR
        slope = ((clean[-1].moisture_vwc or 0) - (clean[0].moisture_vwc or 0)) / hours
        return min(max(-slope, MIN_DRYING_PER_HOUR), MAX_DRYING_PER_HOUR)

    def simulate(self, profile_id: str, hours: int, *, actor: str = "simulation") -> dict:
        """Advance the clock and generate physically consistent readings.

        Soil dries at the recently observed rate. Irrigation that was executed but not
        yet applied raises moisture by the planner's expected gain over the first hour,
        unless a pump fault is injected, in which case the receipt stays "successful"
        while the soil does not respond.
        """
        if profile_id not in self.store.profiles:
            raise KeyError(profile_id)
        profile = self.store.profiles[profile_id]
        state = self._state(profile_id)
        if state.latest_moisture is None:
            raise SafetyError("no_base_reading_for_simulation")
        base = sorted(
            (r for r in state.readings if r.moisture_vwc is not None and r.quality == "ok"),
            key=lambda r: r.timestamp,
        )[-1]
        drying = self._drying_rate_per_hour(state)
        pending = [
            r
            for r in self.store.irrigation_records[profile_id]
            if r.status == "executed" and not r.effect_applied
        ]
        pump_fault = self.store.hardware_faults.get("pump") == "no_water"
        gain_total = 0.0 if pump_fault else sum(
            expected_moisture_gain(profile, r.volume_l) for r in pending
        )
        steps = int(hours * 60 / SIM_STEP_MIN)
        gain_steps = min(steps, 2)
        moisture = state.latest_moisture
        cap = profile.soil_or_substrate.field_capacity_vwc
        created: list[SensorReading] = []
        for index in range(steps):
            now = self.store.advance_time(SIM_STEP_MIN)
            moisture -= drying * SIM_STEP_MIN / 60
            if pending and index < gain_steps:
                moisture += gain_total / gain_steps
            moisture = round(min(max(moisture, 0.0), cap), 4)
            reading = SensorReading(
                sensor_id=base.sensor_id, timestamp=now, moisture_vwc=moisture, quality="ok"
            )
            created.append(reading)
        self.store.add_readings(profile_id, created)
        for record in pending:
            record.effect_applied = True
        new_state = self._state(profile_id)
        self._emit(
            audit(
                "simulation_advanced",
                profile_id,
                actor,
                "advanced",
                details={
                    "hours": hours,
                    "new_readings": len(created),
                    "latest_moisture_vwc": new_state.latest_moisture,
                    "applied_irrigations": [r.operation_id for r in pending],
                    "pump_fault_injected": pump_fault and bool(pending),
                },
            )
        )
        self.store.flush()
        return {
            "hours": hours,
            "new_readings": len(created),
            "simulation_now": self.store.now().isoformat(),
            "applied_irrigations": [r.operation_id for r in pending],
            "recent_state": new_state,
        }

    # ------------------------------------------------------------------ checks

    def check_receipts(self, profile_id: str, lookback_hours: float = 24) -> list[dict]:
        profile = self.store.profiles[profile_id]
        return detect_receipt_conflicts(
            profile,
            self.store.irrigation_records.get(profile_id, []),
            self.store.readings.get(profile_id, []),
            now=self.store.now(),
            lookback_hours=lookback_hours,
        )

    # ------------------------------------------------------------------ controller

    def pause_system(self, profile_id: str, reason: str, actor: str = "system") -> SystemStatus:
        status = self.store.statuses[profile_id]
        already = status.controller_mode == ControllerMode.PAUSED
        status.controller_mode = ControllerMode.PAUSED
        status.valve_open = False
        status.paused_reason = status.paused_reason if already and status.paused_reason else reason
        self._emit(
            audit(
                "system_paused",
                profile_id,
                actor,
                "paused",
                details={"reason": reason, "already_paused": already},
            )
        )
        self.store.flush()
        return status

    def resume_system(self, profile_id: str, user_id: str) -> SystemStatus:
        profile = self.store.profiles[profile_id]
        if profile.safety.allow_agent_resume is False and user_id.strip().lower() == "agent":
            self._emit(
                audit(
                    "system_resume_rejected",
                    profile_id,
                    user_id,
                    "rejected",
                    details={"reason": "agent_cannot_resume_system"},
                )
            )
            self.store.flush()
            raise SafetyError("agent_cannot_resume_system")
        status = self.store.statuses[profile_id]
        status.controller_mode = ControllerMode.AUTO
        status.paused_reason = None
        self._emit(audit("system_resumed", profile_id, user_id, "resumed"))
        self.store.flush()
        return status
