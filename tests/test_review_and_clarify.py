"""Tests for cross-cycle management review, proactive clarification, and composite routing."""

from app.agent.assistant import Assistant, classify
from app.agent.tools import ToolContext, call
from app.scenarios import CASE_IDS, build_workflow

CASE = CASE_IDS[0]


def test_review_cycle_aggregates_irrigations_etc_and_audit_events():
    wf = build_workflow(CASE, "dry")
    a = Assistant(wf, CASE, "S-rev", engine="rule", user_id="operator")
    a.handle("帮我补水")
    a.handle("确认")
    wf.pause_system(CASE, "test_pause", actor="operator")

    ctx = ToolContext(workflow=wf, profile_id=CASE, session_id="S-rev", allowed={"review_cycle"})
    res = call("review_cycle", {"profile_id": CASE, "days": 7}, ctx)
    assert res["ok"] is True
    d = res["data"]
    assert d["days"] == 7
    assert d["executed_count"] == 1
    assert d["operator_runs"] == 1
    assert d["total_volume_l"] > 0
    assert d["cumulative_etc_mm"] > 0
    assert d["applied_over_etc_ratio"] is not None
    assert d["pause_count"] == 1


def test_review_intent_returns_period_summary():
    wf = build_workflow(CASE, "normal")
    r = Assistant(wf, CASE, "S-rev2", engine="rule").handle("做一次近7天管理复盘")
    assert r["intent"] == "review"
    assert "跨周期管理复盘" in r["reply"]
    assert "ETc" in r["reply"]


def test_ambiguous_input_triggers_proactive_clarification():
    wf = build_workflow(CASE, "normal")
    r = Assistant(wf, CASE, "S-clarify", engine="rule").handle("大棚好像有点不对劲")
    assert r["intent"] == "clarify"
    assert r["pending_plan_id"] is None
    assert "1." in r["reply"] and "2." in r["reply"]


def test_composite_diagnose_and_irrigate_routes_to_irrigate():
    intent, _ = classify("先核验探头数据可靠吗，可靠的话帮我补水但别超过 12 分钟")
    assert intent == "irrigate"
