"""Demo workflow bootstrapping and location-independent profile summarization."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

from app.agent.workflow import InMemoryStore, IrrigationWorkflow
from app.config import get_settings
from app.core.models import SensorReading, SiteProfile
from app.services.knowledge import LocalKnowledgeBase
from app.storage import load_store

ROOT = Path(__file__).resolve().parents[2]


def build_demo_workflow() -> IrrigationWorkflow:
    """Load every site profile and seed each site with reproducible demo state."""
    store = InMemoryStore()
    profile_dir = ROOT / "data" / "test_cases"
    profiles = []
    for profile_path in sorted(profile_dir.glob("*.json")):
        profile = SiteProfile.model_validate(
            json.loads(profile_path.read_text(encoding="utf-8-sig"))
        )
        store.add_profile(profile)
        profiles.append(profile)

    explicit_readings: dict[str, list[SensorReading]] = {}
    explicit_latest: list[datetime] = []
    for profile in profiles:
        sensor_path = ROOT / "data" / "sensors" / f"{profile.profile_id}_recent_moisture.jsonl"
        if not sensor_path.exists():
            continue
        with sensor_path.open("r", encoding="utf-8-sig") as handle:
            rows = [json.loads(line) for line in handle if line.strip()]
        readings = [
            SensorReading(
                sensor_id=row["sensor_id"],
                timestamp=row["timestamp"],
                moisture_vwc=row.get("moisture_vwc"),
                quality=row.get("quality", "ok"),
            )
            for row in rows
        ]
        explicit_readings[profile.profile_id] = readings
        if readings:
            latest = max(reading.timestamp for reading in readings)
            if latest.tzinfo is None:
                latest = latest.replace(tzinfo=timezone.utc)
            explicit_latest.append(latest.astimezone(timezone.utc))

    anchor_time = (
        max(explicit_latest)
        if explicit_latest
        else datetime(2026, 12, 10, 0, 0, tzinfo=timezone.utc)
    )
    store.set_simulation_now(anchor_time + timedelta(minutes=5))

    for profile in profiles:
        profile_id = profile.profile_id
        readings = explicit_readings.get(profile_id)
        if readings:
            store.add_readings(profile_id, readings)
            store.weather_summaries[profile_id] = (
                "Loaded profile-specific sensor history; observations are demo/synthetic unless "
                "the dataset metadata explicitly identifies a measured source."
            )
            continue

        target = profile.soil_or_substrate.target_lower_vwc
        generated = [
            SensorReading(
                sensor_id=f"{profile_id}-sim-soil-01",
                timestamp=anchor_time - timedelta(minutes=20),
                moisture_vwc=max(0.01, target - 0.020),
            ),
            SensorReading(
                sensor_id=f"{profile_id}-sim-soil-01",
                timestamp=anchor_time - timedelta(minutes=10),
                moisture_vwc=max(0.01, target - 0.025),
            ),
            SensorReading(
                sensor_id=f"{profile_id}-sim-soil-01",
                timestamp=anchor_time,
                moisture_vwc=max(0.01, target - 0.030),
            ),
        ]
        store.add_readings(profile_id, generated)
        store.weather_summaries[profile_id] = (
            "Synthetic observations generated from this soil/substrate test case; replace "
            "them with measured or real-data-anchored data before scientific evaluation."
        )

    knowledge = LocalKnowledgeBase.from_jsonl(ROOT / "data" / "knowledge" / "knowledge.jsonl")
    settings = get_settings()
    db_file = settings.db_path.strip()
    if db_file:
        db_path = Path(db_file)
        if not db_path.is_absolute():
            db_path = ROOT / db_path
        if settings.resume_db and db_path.exists():
            store = load_store(db_path)
        else:
            store.persist_path = str(db_path)
            store.flush()
    return IrrigationWorkflow(store, knowledge)


def summarize_profile_data(profile: SiteProfile) -> dict[str, object]:
    """Summarize supplied data without inferring an unknown location."""
    soil = profile.soil_or_substrate
    return {
        "case_id": profile.profile_id,
        "location_known": bool(profile.location.region),
        "cultivation_type": profile.engineering.cultivation_type.value,
        "greenhouse_type": profile.engineering.greenhouse_type,
        "area_m2": profile.engineering.area_m2,
        "crop": profile.crop.species,
        "growth_stage": profile.crop.growth_stage.value,
        "root_depth_m": profile.crop.root_depth_m,
        "soil_or_substrate_type": soil.type,
        "texture": soil.texture,
        "field_capacity_vwc": soil.field_capacity_vwc,
        "wilting_point_vwc": soil.wilting_point_vwc,
        "target_vwc_range": [soil.target_lower_vwc, soil.target_upper_vwc],
        "parameter_source": soil.source,
        "parameter_confidence": soil.confidence,
        "irrigation_method": profile.irrigation.method,
        "total_flow_lph": profile.irrigation.total_flow_lph,
        "summary_basis": "supplied soil/substrate, crop, engineering and sensor data",
    }
