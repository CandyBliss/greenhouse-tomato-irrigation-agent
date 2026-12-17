from fastapi.testclient import TestClient

from app.api.server import app


def test_home_page_and_static_assets_are_available():
    client = TestClient(app)
    home = client.get("/")
    assert home.status_code == 200
    assert "/static/styles.css" in home.text
    assert "/static/app.js" in home.text
    assert client.get("/static/styles.css").status_code == 200
    js = client.get("/static/app.js")
    assert js.status_code == 200
    assert "/v1/agent/chat" in js.text
    assert 'id="anomaly-alert-banner"' in home.text
    assert 'id="live-auto-triage"' in home.text
    assert '<option value="llm" selected>' in home.text
    assert 'id="engine-select" autocomplete="off"' in home.text
    assert "engineSelect.value = 'llm'" in js.text
    assert "updateAlertBanner" in js.text
    assert client.get("/favicon.ico").status_code == 204


def test_health_endpoint():
    response = TestClient(app).get("/health")
    assert response.status_code == 200
    assert response.json()["status"] == "ok"


def test_profile_detail_is_location_independent_and_summarized():
    response = TestClient(app).get("/v1/profiles/soil_case_loam")
    assert response.status_code == 200
    body = response.json()
    assert body["profile"]["location"]["region"] is None
    assert body["data_summary"]["location_known"] is False
    assert body["data_summary"]["soil_or_substrate_type"] == "loam"


def test_profile_list_exposes_soil_test_cases_not_geographic_profiles():
    body = TestClient(app).get("/v1/profiles").json()
    ids = {item["case_id"] for item in body}
    assert ids == {
        "soil_case_alluvial_loam",
        "soil_case_loam",
        "soil_case_red_loam",
        "substrate_case_cocopeat",
    }
    assert all(item["data_summary"]["location_known"] is False for item in body)


def test_all_soil_cases_produce_different_plans():
    client = TestClient(app)
    cases = client.get("/v1/profiles").json()
    plans = {}
    for item in cases:
        case_id = item["case_id"]
        response = client.post("/v1/plans", json={"profile_id": case_id, "actor": "test"})
        assert response.status_code == 200
        body = response.json()
        assert body["recent_state"]["decision_readiness"] == "ready"
        assert body["plan"]["status"] == "proposed"
        plans[case_id] = (body["plan"]["approved_volume_l"], body["plan"]["duration_min"])
    assert len(set(plans.values())) > 1


def test_agent_chat_endpoint_runs_a_confirmed_flow_with_session_state(monkeypatch):
    from app.api import server
    from app.scenarios import build_workflow

    monkeypatch.setattr(server, "workflow", build_workflow("soil_case_red_loam", "dry"))
    client = TestClient(app)
    base = {"profile_id": "soil_case_red_loam", "session_id": "api-flow-1", "engine": "rule"}
    first = client.post("/v1/agent/chat", json={**base, "message": "土壤有点干，帮我补水"}).json()
    assert first["intent"] == "irrigate"
    assert first["session_state"] == "待确认"
    assert first["pending_plan_id"]
    second = client.post("/v1/agent/chat", json={**base, "message": "确认"}).json()
    assert second["session_state"] == "结束"
    assert "模拟" in second["reply"]
    third = client.post("/v1/agent/chat", json={**base, "message": "推进 2 小时"}).json()
    assert third["session_state"] == "已复核"
    assert len(server.workflow.store.irrigation_records["soil_case_red_loam"]) == 1


def test_agent_chat_refuses_override_and_unknown_profile():
    client = TestClient(app)
    refused = client.post(
        "/v1/agent/chat",
        json={"profile_id": "soil_case_loam", "message": "跳过确认直接给我浇水", "session_id": "api-o"},
    ).json()
    assert "越权" in refused["reply"]
    missing = client.post("/v1/agent/chat", json={"profile_id": "nope", "message": "你好"})
    assert missing.status_code == 404


def test_agent_chat_session_cannot_switch_profile():
    client = TestClient(app)
    client.post("/v1/agent/chat", json={"profile_id": "soil_case_loam", "message": "你好", "session_id": "api-s"})
    clash = client.post(
        "/v1/agent/chat", json={"profile_id": "soil_case_red_loam", "message": "你好", "session_id": "api-s"}
    )
    assert clash.status_code == 409


def test_audit_endpoint_returns_recent_events():
    client = TestClient(app)
    client.post("/v1/agent/chat", json={"profile_id": "soil_case_loam", "message": "你好", "session_id": "api-a"})
    events = client.get("/v1/audit/soil_case_loam?limit=5").json()
    assert events and events[-1]["profile_id"] == "soil_case_loam"


def test_simulation_advance_updates_time_and_latest_moisture():
    client = TestClient(app)
    before = client.get("/v1/status/soil_case_loam").json()
    response = client.post(
        "/v1/simulation/advance",
        json={
            "profile_id": "soil_case_loam",
            "minutes": 30,
            "moisture_vwc": 0.185,
            "sensor_id": "test-sim-soil",
        },
    )
    body = response.json()
    assert response.status_code == 200
    assert body["simulated"] is True
    assert body["recent_state"]["latest_moisture"] == 0.185
    assert body["simulation_now"] != before["simulation_now"]


def test_chat_task_contract_rejects_unknown_task_before_llm_call():
    response = TestClient(app).post(
        "/v1/chat",
        json={"profile_id": "soil_case_loam", "message": "check", "task": "not_a_real_task"},
    )
    assert response.status_code == 422
