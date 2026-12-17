from app.core.models import ExecuteRequest
from app.scenarios import CASE_IDS, build_workflow

CASE = CASE_IDS[0]


def _plan_and_token(wf, session_id="S1", user="operator-1"):
    plan = wf.create_plan(CASE).plan
    token = wf.confirm_plan(plan.plan_id, user, session_id)
    return plan, token


def _request(plan, token, op="op-1", user="operator-1", session="S1"):
    return ExecuteRequest(
        plan_id=plan.plan_id,
        profile_id=CASE,
        operation_id=op,
        confirmation_token_id=token.token_id,
        user_id=user,
        session_id=session,
    )


def test_failed_attempt_burns_the_token():
    wf = build_workflow(CASE, "dry")
    plan, token = _plan_and_token(wf)
    wrong_user = wf.execute_simulated(_request(plan, token, op="op-1", user="someone-else"))
    assert wrong_user.status.value == "rejected"
    retry = wf.execute_simulated(_request(plan, token, op="op-2"))
    assert retry.status.value == "rejected"
    assert "already_used" in retry.message
    assert not wf.store.irrigation_records[CASE]


def test_token_is_bound_to_its_session():
    wf = build_workflow(CASE, "dry")
    plan, token = _plan_and_token(wf, session_id="S1")
    result = wf.execute_simulated(_request(plan, token, session="S2"))
    assert result.status.value == "rejected"
    assert "session_mismatch" in result.message


def test_expired_token_is_rejected():
    wf = build_workflow(CASE, "dry")
    plan, token = _plan_and_token(wf)
    wf.store.advance_time(10)
    result = wf.execute_simulated(_request(plan, token))
    assert result.status.value == "rejected"
    assert "expired" in result.message


def test_expired_plan_cannot_get_a_token():
    wf = build_workflow(CASE, "dry")
    plan = wf.create_plan(CASE).plan
    wf.store.advance_time(10)
    try:
        wf.confirm_plan(plan.plan_id, "operator-1")
    except Exception as exc:
        assert "plan_expired" in str(exc)
    else:
        raise AssertionError("expired plan must not be confirmable")


def test_write_recheck_rejects_when_moisture_changed_after_planning():
    wf = build_workflow(CASE, "dry")
    plan, token = _plan_and_token(wf)
    wf.advance_simulation(CASE, 1, moisture_vwc=0.30)  # new reading, plan is now stale
    result = wf.execute_simulated(_request(plan, token))
    assert result.status.value == "rejected"
    assert "write_recheck" in result.message


def test_paused_controller_blocks_execution_without_burning_the_token():
    wf = build_workflow(CASE, "dry")
    plan, token = _plan_and_token(wf)
    wf.pause_system(CASE, "test")
    assert wf.execute_simulated(_request(plan, token)).message == "controller_is_paused"
    assert token.used is False


def test_cooldown_blocks_a_second_plan_after_execution():
    wf = build_workflow(CASE, "dry")
    plan, token = _plan_and_token(wf)
    assert wf.execute_simulated(_request(plan, token)).status.value == "executed"
    second = wf.create_plan(CASE).plan
    assert "cooldown_active" in second.blocking_reasons
    assert second.approved_volume_l == 0
