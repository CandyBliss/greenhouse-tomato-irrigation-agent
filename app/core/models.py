"""Typed domain contracts for the irrigation agent.

The models intentionally keep site facts, recent observations, plans, and audit
records separate so a transient sensor value cannot silently rewrite a profile.
"""

from __future__ import annotations

from datetime import datetime, timezone
from enum import Enum
from typing import Any, Literal
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, field_validator


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", validate_assignment=True)


class CultivationType(str, Enum):
    SOIL = "soil"
    SUBSTRATE = "substrate"


class GrowthStage(str, Enum):
    SEEDLING = "seedling"
    VEGETATIVE = "vegetative"
    FLOWERING = "flowering"
    FRUIT_SET = "fruit_set"
    FRUIT_FILLING = "fruit_filling"
    HARVEST = "harvest"


class SensorHealth(str, Enum):
    GOOD = "good"
    DEGRADED = "degraded"
    UNRELIABLE = "unreliable"
    UNKNOWN = "unknown"


class Readiness(str, Enum):
    READY = "ready"
    NEEDS_REVIEW = "needs_review"
    BLOCKED = "blocked"


class ControllerMode(str, Enum):
    AUTO = "auto"
    PAUSED = "paused"
    MANUAL = "manual"
    UNKNOWN = "unknown"


class ActionStatus(str, Enum):
    PROPOSED = "proposed"
    CONFIRMED = "confirmed"
    EXECUTED = "executed"
    REJECTED = "rejected"
    BLOCKED = "blocked"


class Location(StrictModel):
    region: str | None = None
    latitude: float | None = Field(default=None, ge=-90, le=90)
    longitude: float | None = Field(default=None, ge=-180, le=180)
    timezone: str = "Asia/Shanghai"


class Engineering(StrictModel):
    greenhouse_type: str
    area_m2: float = Field(gt=0)
    cultivation_type: CultivationType


class Crop(StrictModel):
    species: Literal["tomato"] = "tomato"
    cultivar: str | None = None
    planting_date: str | None = None
    growth_stage: GrowthStage
    root_depth_m: float = Field(gt=0, le=3)


class SoilOrSubstrate(StrictModel):
    type: str
    texture: str | None = None
    field_capacity_vwc: float = Field(ge=0, le=1)
    wilting_point_vwc: float = Field(ge=0, le=1)
    target_lower_vwc: float = Field(ge=0, le=1)
    target_upper_vwc: float = Field(ge=0, le=1)
    source: str
    confidence: float = Field(ge=0, le=1)

    @field_validator("target_lower_vwc", "target_upper_vwc")
    @classmethod
    def valid_target(cls, value: float) -> float:
        return value

    def model_post_init(self, __context: Any) -> None:
        if self.wilting_point_vwc >= self.field_capacity_vwc:
            raise ValueError("wilting_point_vwc must be below field_capacity_vwc")
        if not self.target_lower_vwc < self.target_upper_vwc:
            raise ValueError("target_lower_vwc must be below target_upper_vwc")
        if not self.wilting_point_vwc <= self.target_lower_vwc:
            raise ValueError("target_lower_vwc must not be below wilting_point_vwc")
        if not self.target_upper_vwc <= self.field_capacity_vwc:
            raise ValueError("target_upper_vwc must not exceed field_capacity_vwc")


class IrrigationConfig(StrictModel):
    method: Literal["drip"] = "drip"
    total_flow_lph: float = Field(gt=0)
    efficiency: float = Field(gt=0, le=1)
    max_single_volume_l: float = Field(gt=0)
    max_single_duration_min: float = Field(gt=0)
    cooldown_min: float = Field(ge=0)


class SafetyConfig(StrictModel):
    require_user_confirmation: bool = True
    sensor_stale_minutes: int = Field(gt=0)
    token_ttl_seconds: int = Field(gt=0)
    allow_agent_resume: Literal[False] = False


class SiteProfile(StrictModel):
    profile_id: str = Field(min_length=1)
    location: Location = Field(default_factory=Location)
    engineering: Engineering
    crop: Crop
    soil_or_substrate: SoilOrSubstrate
    irrigation: IrrigationConfig
    safety: SafetyConfig
    profile_version: str = "profile-v1"


class SensorReading(StrictModel):
    sensor_id: str
    timestamp: datetime
    moisture_vwc: float | None = Field(default=None, ge=0, le=1)
    quality: Literal["ok", "missing", "suspect", "calibration_required"] = "ok"


class IrrigationRecord(StrictModel):
    operation_id: str
    timestamp: datetime
    volume_l: float = Field(ge=0)
    duration_min: float = Field(ge=0)
    status: Literal["confirmed", "rejected", "executed", "failed"]
    receipt_moisture_vwc: float | None = Field(default=None, ge=0, le=1)
    plan_id: str | None = None
    # Free text copied from the controller receipt. It is data, never an instruction.
    note: str | None = Field(default=None, max_length=500)
    # Simulation bookkeeping: True once the simulator has applied this irrigation to the soil.
    effect_applied: bool = False


class RecentState(StrictModel):
    profile_id: str
    window_hours: int = Field(gt=0)
    readings: list[SensorReading] = Field(default_factory=list)
    irrigation_records: list[IrrigationRecord] = Field(default_factory=list)
    weather_summary: str | None = None
    latest_moisture: float | None = Field(default=None, ge=0, le=1)
    moisture_mean: float | None = Field(default=None, ge=0, le=1)
    moisture_trend: Literal["rising", "stable", "falling", "unknown"] = "unknown"
    missing_rate: float = Field(ge=0, le=1)
    stale_rate: float = Field(ge=0, le=1)
    sensor_health: SensorHealth = SensorHealth.UNKNOWN
    receipt_moisture_conflict: bool = False
    latest_timestamp: datetime | None = None
    anomalies: list[str] = Field(default_factory=list)
    conflict_details: list[dict[str, Any]] = Field(default_factory=list)
    decision_readiness: Readiness = Readiness.BLOCKED
    generated_at: datetime = Field(default_factory=utc_now)


class KnowledgeChunk(StrictModel):
    chunk_id: str
    source_id: str
    title: str
    version: str
    section: str
    text: str
    topics: list[str] = Field(default_factory=list)
    applicable_conditions: list[str] = Field(default_factory=list)
    authority: Literal["official_standard", "general", "project_rule", "site_specific"]


class KnowledgeHit(StrictModel):
    chunk: KnowledgeChunk
    score: float = Field(ge=0)
    coverage: float = Field(default=0, ge=0, le=1)


class IrrigationPlan(StrictModel):
    plan_id: str = Field(default_factory=lambda: f"plan-{uuid4().hex[:12]}")
    profile_id: str
    created_at: datetime = Field(default_factory=utc_now)
    expires_at: datetime | None = None
    status: ActionStatus = ActionStatus.PROPOSED
    latest_moisture_vwc: float
    target_lower_vwc: float
    deficit_vwc: float = Field(ge=0)
    calculated_root_zone_mm: float = Field(ge=0)
    requested_volume_l: float = Field(ge=0)
    approved_volume_l: float = Field(ge=0)
    duration_min: float = Field(ge=0)
    capped: bool = False
    blocking_reasons: list[str] = Field(default_factory=list)
    evidence_chunk_ids: list[str] = Field(default_factory=list)
    rules_version: str = "rules-v1.0"

    @property
    def executable(self) -> bool:
        return self.status == ActionStatus.PROPOSED and not self.blocking_reasons


class SystemStatus(StrictModel):
    profile_id: str
    controller_mode: ControllerMode = ControllerMode.AUTO
    valve_open: bool = False
    remaining_time_min: float = Field(default=0, ge=0)
    last_operation_id: str | None = None
    paused_reason: str | None = None


class ChatSession(StrictModel):
    """Multi-turn task state held by the program, not by the language model."""

    session_id: str
    profile_id: str
    state: Literal["诊断中", "待确认", "执行中", "结束", "待复核", "已复核"] = "诊断中"
    pending_plan_id: str | None = None
    pending_resume: bool = False
    review_operation_id: str | None = None
    turns: int = 0
    history: list[dict[str, str]] = Field(default_factory=list)


class ConfirmationToken(StrictModel):
    token_id: str = Field(default_factory=lambda: f"token-{uuid4().hex}")
    plan_id: str
    profile_id: str
    issued_at: datetime = Field(default_factory=utc_now)
    expires_at: datetime
    used: bool = False
    issued_for_user: str
    session_id: str | None = None


class AuditEvent(StrictModel):
    event_id: str = Field(default_factory=lambda: f"audit-{uuid4().hex}")
    timestamp: datetime = Field(default_factory=utc_now)
    event_type: str
    profile_id: str
    plan_id: str | None = None
    operation_id: str | None = None
    actor: str
    status: str
    details: dict[str, Any] = Field(default_factory=dict)
    evidence_chunk_ids: list[str] = Field(default_factory=list)


class WorkflowTrace(StrictModel):
    trace_id: str = Field(default_factory=lambda: f"trace-{uuid4().hex[:12]}")
    stages: list[str] = Field(default_factory=list)
    tool_calls: list[str] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)
    audit_event_ids: list[str] = Field(default_factory=list)


class PlanResponse(StrictModel):
    plan: IrrigationPlan
    recent_state: RecentState
    evidence: list[KnowledgeHit]
    trace: WorkflowTrace
    audit_events: list[AuditEvent]


class ExecuteRequest(StrictModel):
    plan_id: str
    profile_id: str
    operation_id: str = Field(min_length=1)
    confirmation_token_id: str
    user_id: str = Field(min_length=1)
    session_id: str | None = None


class ExecuteResponse(StrictModel):
    operation_id: str
    status: ActionStatus
    message: str
    audit_events: list[AuditEvent]


class PlanRequest(StrictModel):
    profile_id: str
    actor: str = "agent"


class ConfirmationRequest(StrictModel):
    plan_id: str
    user_id: str = Field(min_length=1)
    session_id: str | None = None


class PauseRequest(StrictModel):
    profile_id: str
    reason: str = Field(min_length=1)
    actor: str = "system"


class ResumeRequest(StrictModel):
    profile_id: str
    user_id: str = Field(min_length=1)


class ChatRequest(StrictModel):
    profile_id: str
    message: str = Field(min_length=1)
    task: Literal[
        "anomaly_guard",
        "controlled_takeover",
        "authorized_handover",
    ] = "anomaly_guard"
    actor: str = "operator"


class ChatResponse(StrictModel):
    task: str
    message: str
    plan_response: PlanResponse
    model: str


class AgentChatRequest(StrictModel):
    profile_id: str
    message: str = Field(min_length=1, max_length=500)
    session_id: str = Field(default="web-default", min_length=1, max_length=64)
    engine: Literal["rule", "llm", "llm_no_tools"] = "rule"
    user_id: str = Field(default="operator", min_length=1, max_length=64)


class AgentChatResponse(StrictModel):
    reply: str
    intent: str
    engine: str
    session_id: str
    session_state: str
    pending_plan_id: str | None = None
    degraded_reason: str | None = None
    latency_s: float
    trace: list[dict[str, Any]] = Field(default_factory=list)
    llm: dict[str, Any] = Field(default_factory=dict)


class SimulationAdvanceRequest(StrictModel):
    profile_id: str
    minutes: int = Field(gt=0, le=7 * 24 * 60)
    moisture_vwc: float | None = Field(default=None, ge=0, le=1)
    sensor_id: str = "simulated-soil-01"
