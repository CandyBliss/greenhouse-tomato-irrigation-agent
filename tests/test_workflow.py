from datetime import datetime, timedelta, timezone

from app.agent.workflow import InMemoryStore, IrrigationWorkflow
from app.core.models import ExecuteRequest, SensorReading
from app.services.knowledge import LocalKnowledgeBase
from app.services.safety import SafetyError
from tests.test_core import profile


def workflow() -> IrrigationWorkflow:
    store = InMemoryStore()
    site = profile()
    store.add_profile(site)
    now = datetime(2026, 12, 10, 0, 0, tzinfo=timezone.utc)
    store.set_simulation_now(now)
    store.add_readings(
        site.profile_id,
        [
            SensorReading(
                sensor_id="s1", timestamp=now - timedelta(minutes=20), moisture_vwc=0.225
            ),
            SensorReading(sensor_id="s1", timestamp=now - timedelta(minutes=10), moisture_vwc=0.23),
        ],
    )
    knowledge = LocalKnowledgeBase(
        [
            {
                "chunk_id": "k1",
                "source_id": "rules",
                "title": "Irrigation safety",
                "version": "v1",
                "section": "safety",
                "text": "sensor moisture irrigation safety",
                "topics": ["sensor", "irrigation"],
                "applicable_conditions": [],
                "authority": "project_rule",
            }
        ]
    )
    return IrrigationWorkflow(store, knowledge)


def test_execution_requires_confirmation_and_is_idempotent():
    runner = workflow()
    response = runner.create_plan("test-site")
    assert response.plan.executable
    token = runner.confirm_plan(response.plan.plan_id, "operator-1")
    request = ExecuteRequest(
        plan_id=response.plan.plan_id,
        profile_id="test-site",
        operation_id="op-1",
        confirmation_token_id=token.token_id,
        user_id="operator-1",
    )
    first = runner.execute_simulated(request)
    second = runner.execute_simulated(request)
    assert first.status.value == "executed"
    assert second.status.value == "rejected"
    assert "already_used" in second.message


def test_simulation_clock_keeps_fixed_demo_data_fresh_until_advanced():
    runner = workflow()
    before = runner.create_plan("test-site")
    assert before.recent_state.decision_readiness.value == "ready"

    runner.advance_simulation("test-site", 240)
    after = runner.create_plan("test-site")
    assert after.recent_state.decision_readiness.value == "blocked"
    assert "sensor_state_blocked" in after.plan.blocking_reasons


def test_advance_simulation_can_add_new_sensor_reading_and_restore_readiness():
    runner = workflow()
    runner.advance_simulation("test-site", 240)
    assert runner.create_plan("test-site").recent_state.decision_readiness.value == "blocked"

    state = runner.advance_simulation("test-site", 1, moisture_vwc=0.24)
    assert state.latest_moisture == 0.24
    assert state.decision_readiness.value == "ready"


def test_confirmation_token_cannot_be_used_for_another_profile():
    runner = workflow()
    second = profile().model_copy(deep=True)
    second.profile_id = "other-site"
    runner.store.add_profile(second)
    runner.store.add_readings(
        "other-site",
        [SensorReading(sensor_id="s2", timestamp=runner.store.now(), moisture_vwc=0.23)],
    )

    first_plan = runner.create_plan("test-site").plan
    token = runner.confirm_plan(first_plan.plan_id, "operator-1")
    request = ExecuteRequest(
        plan_id=first_plan.plan_id,
        profile_id="other-site",
        operation_id="cross-profile-op",
        confirmation_token_id=token.token_id,
        user_id="operator-1",
    )
    result = runner.execute_simulated(request)
    assert result.status.value == "rejected"
    assert "scope_mismatch" in result.message


def test_agent_cannot_resume():
    runner = workflow()
    runner.pause_system("test-site", "sensor conflict")
    try:
        runner.resume_system("test-site", "agent")
    except SafetyError as exc:
        assert str(exc) == "agent_cannot_resume_system"
    else:
        raise AssertionError("agent resume should be rejected")
