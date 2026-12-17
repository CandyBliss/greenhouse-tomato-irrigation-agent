"""Tests for Task 2 (agronomic multi-objective compromise) and Task 3 (fuzzy experience constraints)."""

import pytest

from app.agent.assistant import Assistant
from app.agent.tools import ToolContext, call
from app.scenarios import CASE_IDS, build_workflow

CASE = CASE_IDS[0]


def test_fraction_and_duration_override_respect_hardware_caps():
    wf = build_workflow(CASE, "dry")
    full = wf.create_plan(CASE).plan
    half = wf.create_plan(CASE, fraction=0.5).plan
    assert half.approved_volume_l == pytest.approx(full.approved_volume_l * 0.5, abs=0.5)
    assert half.duration_min == pytest.approx(full.duration_min * 0.5, abs=0.2)

    tight = wf.create_plan(CASE, max_duration_override_min=10.0).plan
    assert tight.duration_min <= 10.0
    assert tight.capped is True

    # Operator override can only tighten, never exceed hardware max_single_duration_min.
    hw_max = wf.store.profiles[CASE].irrigation.max_single_duration_min
    loose = wf.create_plan(CASE, max_duration_override_min=120.0).plan
    assert loose.duration_min <= hw_max


def test_weather_et_includes_48h_forecast_and_humidity_risk():
    wf = build_workflow(CASE, "dry")
    wf.store.forecast_overrides[CASE] = [
        {"date": "2026-06-02", "t_max_c": 22.0, "t_min_c": 16.0, "rh_pct": 91.0, "precip_mm": 18.0, "solar_mj_m2_day": 6.5},
        {"date": "2026-06-03", "t_max_c": 21.0, "t_min_c": 15.0, "rh_pct": 89.0, "precip_mm": 12.0, "solar_mj_m2_day": 7.0},
    ]
    ctx = ToolContext(workflow=wf, profile_id=CASE, session_id="S-wx", allowed={"query_weather_et"})
    res = call("query_weather_et", {"profile_id": CASE}, ctx)
    assert res["ok"] is True
    assert res["data"]["high_humidity_or_rain_risk"] is True
    assert len(res["data"]["forecast_48h"]) == 2


def test_new_agronomic_knowledge_entries_are_retrievable():
    wf = build_workflow(CASE, "normal")
    hits_harvest = wf.knowledge.search("转色成熟期控水防裂果", limit=2)
    hits_humidity = wf.knowledge.search("阴雨高湿灰霉病控水", limit=2)
    assert hits_harvest and hits_harvest[0].chunk.chunk_id == "agri-tomato-harvest-001"
    assert hits_humidity and hits_humidity[0].chunk.chunk_id == "agri-tomato-humidity-001"


def test_fuzzy_experience_fallback_for_unknown_phrasing_routes_to_llm_only():
    wf = build_workflow(CASE, "dry")
    # Rule engine does not understand complex weather/agronomic phrasing when it misses keywords.
    a_rule = Assistant(wf, CASE, "S-r", engine="rule")
    r_rule = a_rule.handle("明天要起雾下大雨了，棚里闷得很，帮我看下怎么折中")
    assert r_rule["intent"] == "unknown"
    assert "没有理解" in r_rule["reply"]
