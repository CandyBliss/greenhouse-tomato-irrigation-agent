from datetime import datetime, timedelta, timezone

from app.core.models import SensorReading, SiteProfile
from app.services.irrigation import plan_irrigation
from app.services.knowledge import LocalKnowledgeBase
from app.services.safety import build_recent_state, validate_plan


def profile() -> SiteProfile:
    return SiteProfile.model_validate(
        {
            "profile_id": "test-site",
            "location": {"region": "Test", "timezone": "UTC"},
            "engineering": {"greenhouse_type": "demo", "area_m2": 80, "cultivation_type": "soil"},
            "crop": {"growth_stage": "fruit_filling", "root_depth_m": 0.3},
            "soil_or_substrate": {
                "type": "loam",
                "field_capacity_vwc": 0.38,
                "wilting_point_vwc": 0.12,
                "target_lower_vwc": 0.26,
                "target_upper_vwc": 0.34,
                "source": "test",
                "confidence": 1.0,
            },
            "irrigation": {
                "total_flow_lph": 2400,
                "efficiency": 0.9,
                "max_single_volume_l": 1200,
                "max_single_duration_min": 30,
                "cooldown_min": 20,
            },
            "safety": {
                "sensor_stale_minutes": 180,
                "token_ttl_seconds": 300,
                "allow_agent_resume": False,
            },
        }
    )


def test_deterministic_plan_uses_profile_parameters():
    site = profile()
    now = datetime.now(timezone.utc)
    state = build_recent_state(
        site,
        [SensorReading(sensor_id="s1", timestamp=now, moisture_vwc=0.225)],
        now=now,
    )
    plan = plan_irrigation(site, state)
    assert round(plan.deficit_vwc, 3) == 0.035
    assert round(plan.calculated_root_zone_mm, 2) == 10.5
    assert round(plan.requested_volume_l, 2) == 933.33
    assert round(plan.duration_min, 2) == 23.33
    assert validate_plan(site, state, plan).blocking_reasons == []


def test_stale_sensor_blocks_plan():
    site = profile()
    now = datetime.now(timezone.utc)
    state = build_recent_state(
        site,
        [SensorReading(sensor_id="s1", timestamp=now - timedelta(hours=4), moisture_vwc=0.2)],
        now=now,
    )
    assert state.decision_readiness.value == "blocked"
    plan = plan_irrigation(site, state)
    plan = validate_plan(site, state, plan)
    assert "sensor_state_blocked" in plan.blocking_reasons


def test_knowledge_store_preserves_traceable_source(tmp_path):
    knowledge_path = tmp_path / "knowledge.jsonl"
    knowledge_path.write_text(
        '{"chunk_id":"k1","source_id":"rules","title":"Sensor safety","version":"v1","section":"safety","text":"stale sensor blocks planning","topics":["sensor"],"applicable_conditions":[],"authority":"project_rule"}\n',
        encoding="utf-8",
    )
    hits = LocalKnowledgeBase.from_jsonl(knowledge_path).search("sensor safety")
    assert hits[0].chunk.chunk_id == "k1"
    assert hits[0].chunk.source_id == "rules"
