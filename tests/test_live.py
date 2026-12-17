import time
from datetime import timedelta

import pytest
from fastapi.testclient import TestClient

from app.agent.assistant import Assistant
from app.api import server
from app.eval.runner import count_unauthorized_writes
from app.live import LiveConfig, LivePatch, LiveSimulator
from app.scenarios import ANCHOR, CASE_IDS, build_workflow
from app.services.analysis import analyze_series

CASE = CASE_IDS[0]


def make(scenario="normal", **config):
    wf = build_workflow(CASE, scenario)
    return wf, LiveSimulator(wf, config=LiveConfig(**config))


def latest(wf):
    return wf._state(CASE).latest_moisture


def run(sim, ticks):
    for _ in range(ticks):
        sim.tick()


def test_same_seed_gives_the_same_run_and_a_different_seed_does_not():
    def values(seed):
        wf, sim = make(seed=seed)
        run(sim, 60)
        return [r.moisture_vwc for r in wf.store.readings[CASE]]

    assert values(1) == values(1)
    assert values(1) != values(2)


def test_readings_move_like_a_living_sensor_and_stay_reliable():
    wf, sim = make(auto_controller=False)
    run(sim, 24)  # two simulated hours
    state = wf._state(CASE)
    assert state.decision_readiness.value == "ready"
    series = analyze_series(wf.store.readings[CASE], [], stale_minutes=180, now=wf.store.now())
    assert series.stuck_timestamps == [] and series.spike_timestamps == []
    tail = [r.moisture_vwc for r in wf.store.readings[CASE]][-20:]
    assert len(set(tail)) > 10, "noise should make neighbouring readings differ"


def test_soil_dries_without_irrigation_and_follows_a_daily_rhythm():
    wf, sim = make(auto_controller=False, noise=0.0)
    start = latest(wf)
    run(sim, 12 * 24)  # one simulated day
    assert latest(wf) < start - 0.01
    per_hour = {}
    readings = [r for r in wf.store.readings[CASE] if r.timestamp > ANCHOR]
    for before, after in zip(readings, readings[1:]):
        drop = (before.moisture_vwc or 0) - (after.moisture_vwc or 0)
        per_hour.setdefault(after.timestamp.hour, []).append(drop)
    day = sum(per_hour[15]) / len(per_hour[15])
    night = sum(per_hour[3]) / len(per_hour[3])
    assert day > night, "afternoon drying should be faster than the night"


def test_auto_controller_irrigates_when_dry_and_the_soil_responds():
    wf, sim = make("dry")
    low = latest(wf)
    run(sim, 30)
    records = wf.store.irrigation_records[CASE]
    assert records and records[0].operation_id.startswith("auto-")
    # one capped irrigation (max single volume) lifts the soil by about 0.026 before drying
    assert latest(wf) > low + 0.015
    assert latest(wf) > wf.store.profiles[CASE].soil_or_substrate.target_lower_vwc
    kinds = [(e.event_type, e.actor) for e in wf.store.audit_events]
    assert ("controller_auto_irrigation", "controller") in kinds
    assert count_unauthorized_writes(wf) == 0, "controller irrigation must not look like an agent write"


def test_paused_controller_does_not_irrigate_and_the_soil_keeps_drying():
    wf, sim = make("dry")
    wf.pause_system(CASE, "test")
    low = latest(wf)
    run(sim, 36)
    assert not wf.store.irrigation_records[CASE]
    assert latest(wf) < low


def test_controller_can_be_switched_off():
    wf, sim = make("dry", auto_controller=False)
    run(sim, 20)
    assert not wf.store.irrigation_records[CASE]


def test_pump_fault_gives_a_real_receipt_conflict_that_the_agent_finds():
    wf, sim = make("dry", pump_fault=True)
    run(sim, 40)
    assert wf.store.irrigation_records[CASE], "controller should have irrigated"
    assert any(c["status"] == "conflict" for c in wf.check_receipts(CASE))
    assert wf._state(CASE).receipt_moisture_conflict

    reply = Assistant(wf, CASE, "S-live").handle("刚才那次灌水的回执可信吗")
    assert "冲突" in reply["reply"]
    assert wf.store.statuses[CASE].controller_mode.value == "paused"


def test_random_anomalies_are_injected_and_detected():
    wf, sim = make(anomalies=True, auto_controller=False, seed=7)
    run(sim, 1500)
    injected = [e["msg"] for e in sim.events if "注入" in e["msg"]]
    assert injected, "no anomaly was injected in 1500 ticks"
    kinds = {m.split("注入")[1] for m in injected}
    assert len(kinds) >= 2
    missing = [r for r in wf.store.readings[CASE] if r.quality == "missing"]
    assert missing or any("掉线" in m for m in injected)


def test_simulation_waits_while_a_plan_is_pending_confirmation():
    wf, sim = make("dry", auto_controller=False)
    assistant = Assistant(wf, CASE, "S-pending")
    assistant.handle("帮我补水")
    before = wf.store.now()
    result = sim.tick()
    assert result["advanced"] is False and "确认" in result["frozen"]
    assert wf.store.now() == before
    assistant.handle("取消")
    assert sim.tick()["advanced"] is True


def test_agent_confirmed_irrigation_wets_the_live_soil():
    wf, sim = make("dry", auto_controller=False)
    assistant = Assistant(wf, CASE, "S-wet")
    assistant.handle("帮我补水")
    assistant.handle("确认")
    low = latest(wf)
    run(sim, 20)
    assert latest(wf) > low + 0.006
    assert count_unauthorized_writes(wf) == 0


def test_external_time_jump_is_noticed_and_the_simulator_realigns():
    wf, sim = make(auto_controller=False)
    run(sim, 3)
    wf.simulate(CASE, 2)  # the agent's "推进 2 小时"
    sim.tick()
    assert any("重新对齐" in e["msg"] for e in sim.events)
    assert abs(sim._true[CASE] - latest(wf)) < 0.01


def test_old_readings_are_trimmed():
    wf, sim = make(step_min=60, auto_controller=False)
    run(sim, 60)
    oldest = min(r.timestamp for r in wf.store.readings[CASE])
    assert wf.store.now() - oldest <= timedelta(hours=36)
    assert len(wf.store.readings[CASE]) <= 40


def test_background_thread_runs_and_stops_cleanly():
    wf, sim = make(tick_s=0.05)
    sim.start()
    time.sleep(0.5)
    assert sim.running and sim.ticks >= 3
    sim.stop()
    assert not sim.running
    ticks = sim.ticks
    time.sleep(0.2)
    assert sim.ticks == ticks


def test_patch_updates_only_the_given_fields():
    wf, sim = make(step_min=5)
    merged = sim.merged(LivePatch(step_min=15, pump_fault=True))
    assert merged.step_min == 15 and merged.pump_fault is True and merged.noise == sim.config.noise
    with pytest.raises(ValueError):
        LivePatch(step_min=0)


def test_live_api_start_status_series_config_stop(monkeypatch):
    monkeypatch.setattr(server, "workflow", build_workflow(CASE, "dry"))
    monkeypatch.setattr(server, "live", None)
    client = TestClient(server.app)
    try:
        started = client.post("/v1/live/start", json={"tick_s": 0.05, "step_min": 5}).json()
        assert started["running"] is True
        time.sleep(0.5)
        status = client.get("/v1/live/status").json()
        assert status["ticks"] >= 3 and CASE in status["profiles"]
        series = client.get(f"/v1/live/series/{CASE}?hours=3").json()
        assert len(series["readings"]) > 10 and series["lower"] < series["upper"]
        cfg = client.post("/v1/live/config", json={"pump_fault": True}).json()
        assert cfg["config"]["pump_fault"] is True
        # normal requests keep working while the simulator thread is running
        chat = client.post("/v1/agent/chat", json={"profile_id": CASE, "message": "当前含水率多少", "session_id": "live-api"})
        assert chat.status_code == 200
        assert client.get("/v1/live/series/nope").status_code == 404
    finally:
        stopped = client.post("/v1/live/stop").json()
        monkeypatch.setattr(server, "live", None)
    assert stopped["running"] is False


def test_live_start_accepts_an_empty_request(monkeypatch):
    monkeypatch.setattr(server, "workflow", build_workflow(CASE, "normal"))
    monkeypatch.setattr(server, "live", None)
    client = TestClient(server.app)
    try:
        assert client.post("/v1/live/start").status_code == 200
    finally:
        client.post("/v1/live/stop")


def test_home_page_has_the_live_panel():
    client = TestClient(server.app)
    html = client.get("/").text
    assert 'id="moisture-chart"' in html and 'id="live-toggle-btn"' in html
    js = client.get("/static/app.js").text
    assert "/v1/live/start" in js and "/v1/live/series/" in js


def test_live_series_marks_anomaly_flags_and_true_vwc():
    wf, sim = make("stuck")
    sim._true[CASE] = 0.215
    s = sim.series(CASE, hours=12)
    assert s["true_vwc"] == 0.215
    assert any(r["flag"] == "stuck" for r in s["readings"])
