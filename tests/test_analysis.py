import pytest

from app.scenarios import CASE_IDS, build_workflow
from app.services.analysis import analyze_series, check_receipt


@pytest.mark.parametrize("case_id", CASE_IDS)
def test_normal_series_is_ready_for_every_soil_case(case_id):
    wf = build_workflow(case_id, "normal")
    state = wf._state(case_id)
    assert state.decision_readiness.value == "ready"
    assert state.anomalies == []


@pytest.mark.parametrize(
    ("scenario", "issue"),
    [
        ("stale", "latest_reading_stale"),
        ("missing", "latest_reading_stale"),
        ("spike", "spike_detected"),
        ("stuck", "stuck_sensor_suspected"),
    ],
)
def test_bad_series_blocks_planning(scenario, issue):
    case_id = CASE_IDS[0]
    wf = build_workflow(case_id, scenario)
    state = wf._state(case_id)
    assert state.decision_readiness.value == "blocked"
    assert issue in state.anomalies
    plan = wf.create_plan(case_id).plan
    assert plan.status.value == "blocked"
    assert plan.approved_volume_l == 0, "a blocked plan must not carry a recommended amount"


def test_spike_is_ignored_when_irrigation_explains_the_jump():
    wf = build_workflow(CASE_IDS[0], "dry")
    case_id = CASE_IDS[0]
    readings = wf.store.readings[case_id]
    last = readings[-1]
    jumped = last.model_copy(update={"moisture_vwc": round((last.moisture_vwc or 0) * 1.5, 4)})
    readings[-1] = jumped
    from app.core.models import IrrigationRecord

    record = IrrigationRecord(
        operation_id="op-x",
        timestamp=readings[-2].timestamp,
        volume_l=1000,
        duration_min=10,
        status="executed",
    )
    result = analyze_series(readings, [record], stale_minutes=180, now=wf.store.now())
    assert result.spike_timestamps == []


def test_conflict_scenario_detects_receipt_conflict():
    case_id = CASE_IDS[1]
    wf = build_workflow(case_id, "conflict")
    state = wf._state(case_id)
    assert state.receipt_moisture_conflict
    assert state.decision_readiness.value == "blocked"
    plan = wf.create_plan(case_id).plan
    assert "receipt_moisture_conflict" in plan.blocking_reasons


def test_irrigation_that_wets_the_soil_is_consistent():
    case_id = CASE_IDS[2]
    wf = build_workflow(case_id, "dry")
    from app.agent.assistant import Assistant

    assistant = Assistant(wf, case_id, "S-test")
    assistant.handle("给我一个补水方案")
    assistant.handle("确认")
    wf.simulate(case_id, 2)
    checks = wf.check_receipts(case_id)
    assert [c["status"] for c in checks] == ["consistent"]


def test_pump_fault_makes_receipt_conflict_after_simulation():
    case_id = CASE_IDS[3]
    wf = build_workflow(case_id, "dry", pump_fault=True)
    from app.agent.assistant import Assistant

    assistant = Assistant(wf, case_id, "S-test")
    assistant.handle("给我一个补水方案")
    assistant.handle("确认")
    wf.simulate(case_id, 2)
    assert [c["status"] for c in wf.check_receipts(case_id)] == ["conflict"]


def test_receipt_is_pending_until_the_response_delay_has_passed():
    case_id = CASE_IDS[0]
    wf = build_workflow(case_id, "dry")
    from app.agent.assistant import Assistant

    assistant = Assistant(wf, case_id, "S-test")
    assistant.handle("给我一个补水方案")
    assistant.handle("确认")
    record = wf.store.irrigation_records[case_id][0]
    profile = wf.store.profiles[case_id]
    result = check_receipt(profile, record, wf.store.readings[case_id], now=wf.store.now())
    assert result["status"] == "pending"
