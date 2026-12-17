"""FastAPI transport layer for the Greenhouse Tomato Irrigation Agent."""

from __future__ import annotations

import functools
import threading
from pathlib import Path

from fastapi import FastAPI, HTTPException, Response
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

from app.agent.assistant import Assistant
from app.agent.llm import narrate_plan
from app.api.bootstrap import build_demo_workflow, summarize_profile_data
from app.core.models import (
    AgentChatRequest,
    AgentChatResponse,
    ChatRequest,
    ChatResponse,
    ConfirmationRequest,
    ExecuteRequest,
    ExecuteResponse,
    PauseRequest,
    PlanRequest,
    PlanResponse,
    ResumeRequest,
    SimulationAdvanceRequest,
)
from app.live import LivePatch, LiveSimulator
from app.logging_setup import configure_logging
from app.services.safety import SafetyError

STATIC_DIR = Path(__file__).resolve().parents[1] / "static"

STORE_LOCK = threading.RLock()  # single simulated database, shared with the live simulator thread


def locked(fn):
    """Run a route while holding the store lock, so requests never interleave with a simulator tick."""

    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        with STORE_LOCK:
            return fn(*args, **kwargs)

    return wrapper


configure_logging()
workflow = build_demo_workflow()
app = FastAPI(title="Greenhouse Tomato Irrigation Agent", version="0.3.0")
app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")


@app.get("/", include_in_schema=False)
def home() -> FileResponse:
    return FileResponse(STATIC_DIR / "index.html")


@app.get("/favicon.ico", include_in_schema=False)
def favicon() -> Response:
    return Response(status_code=204)


@app.get("/health")
def health() -> dict[str, str]:
    return {"status": "ok", "mode": "simulated_controller"}


@app.get("/v1/profiles/{profile_id}")
@locked
def get_profile(profile_id: str):
    profile = workflow.store.profiles.get(profile_id)
    if profile is None:
        raise HTTPException(status_code=404, detail="profile_not_found")
    return {"profile": profile, "data_summary": summarize_profile_data(profile)}


@app.get("/v1/profiles")
@locked
def list_profiles() -> list[dict[str, object]]:
    profiles = sorted(workflow.store.profiles.values(), key=lambda item: item.profile_id)
    return [
        {
            "case_id": profile.profile_id,
            "data_summary": summarize_profile_data(profile),
        }
        for profile in profiles
    ]


@app.get("/v1/status/{profile_id}")
@locked
def get_status(profile_id: str):
    if profile_id not in workflow.store.profiles:
        raise HTTPException(status_code=404, detail="profile_not_found")
    return {
        "simulation_now": workflow.store.now(),
        "system_status": workflow.store.statuses[profile_id],
        "recent_state": workflow._state(profile_id),
        "simulated": True,
    }


@app.post("/v1/plans", response_model=PlanResponse)
@locked
def create_plan(request: PlanRequest) -> PlanResponse:
    if request.profile_id not in workflow.store.profiles:
        raise HTTPException(status_code=404, detail="profile_not_found")
    return workflow.create_plan(request.profile_id, actor=request.actor)


@app.post("/v1/chat", response_model=ChatResponse)
def chat(request: ChatRequest) -> ChatResponse:
    if request.profile_id not in workflow.store.profiles:
        raise HTTPException(status_code=404, detail="profile_not_found")
    with STORE_LOCK:
        plan_response = workflow.create_plan(request.profile_id, actor=request.actor)
    try:
        message = narrate_plan(
            plan_response,
            f"task={request.task}; user_message={request.message}",
            profile_facts=summarize_profile_data(workflow.store.profiles[request.profile_id]),
        )
    except Exception as exc:
        raise HTTPException(status_code=503, detail=f"llm_unavailable: {exc}") from exc
    from app.config import get_settings

    return ChatResponse(
        task=request.task,
        message=message,
        plan_response=plan_response,
        model=get_settings().spark_model,
    )


@app.post("/v1/agent/chat", response_model=AgentChatResponse)
def agent_chat(request: AgentChatRequest) -> AgentChatResponse:
    """Multi-turn agent: precheck routing, tool calls, state machine, confirmed writes."""
    if request.profile_id not in workflow.store.profiles:
        raise HTTPException(status_code=404, detail="profile_not_found")
    with STORE_LOCK:
        existing = workflow.store.sessions.get(request.session_id)
        if existing is not None and existing.profile_id != request.profile_id:
            raise HTTPException(status_code=409, detail="session_belongs_to_another_profile")
        assistant = Assistant(
            workflow,
            request.profile_id,
            request.session_id,
            engine=request.engine,
            user_id=request.user_id,
        )
        result = assistant.handle(request.message)
    return AgentChatResponse(
        reply=result["reply"],
        intent=result["intent"],
        engine=result["engine"],
        session_id=request.session_id,
        session_state=result["session_state"],
        pending_plan_id=result["pending_plan_id"],
        degraded_reason=result["degraded_reason"],
        latency_s=result["latency_s"],
        trace=result["trace"],
        llm=result["llm"],
    )


live: LiveSimulator | None = None


def _live() -> LiveSimulator:
    """The live simulator is bound to the current store; rebuild it if the store is replaced."""
    global live
    if live is None or live.workflow is not workflow:
        if live is not None:
            live.stop()
        live = LiveSimulator(workflow, STORE_LOCK)
    return live


@app.post("/v1/live/start")
def live_start(patch: LivePatch | None = None):
    """Start the background simulation (or update its settings if it is already running)."""
    simulator = _live()
    simulator.start(patch)
    return simulator.snapshot()


@app.post("/v1/live/config")
def live_config(patch: LivePatch):
    simulator = _live()
    simulator.configure(simulator.merged(patch))
    return simulator.snapshot()


@app.post("/v1/live/stop")
def live_stop():
    simulator = _live()
    simulator.stop()
    return simulator.snapshot()


@app.get("/v1/live/status")
def live_status():
    return _live().snapshot()


@app.get("/v1/live/series/{profile_id}")
def live_series(profile_id: str, hours: float = 6):
    if profile_id not in workflow.store.profiles:
        raise HTTPException(status_code=404, detail="profile_not_found")
    return _live().series(profile_id, max(0.5, min(hours, 36)))


@app.get("/v1/audit/{profile_id}")
@locked
def get_audit(profile_id: str, limit: int = 30):
    if profile_id not in workflow.store.profiles:
        raise HTTPException(status_code=404, detail="profile_not_found")
    events = [e for e in workflow.store.audit_events if e.profile_id == profile_id]
    return events[-max(1, min(limit, 200)) :]


@app.post("/v1/confirmations")
@locked
def confirm_plan(request: ConfirmationRequest):
    try:
        token = workflow.confirm_plan(request.plan_id, request.user_id, request.session_id)
    except (KeyError, SafetyError) as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return token


@app.post("/v1/executions/simulated", response_model=ExecuteResponse)
@locked
def execute_simulated(request: ExecuteRequest) -> ExecuteResponse:
    try:
        return workflow.execute_simulated(request)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@app.post("/v1/simulation/advance")
@locked
def advance_simulation(request: SimulationAdvanceRequest):
    try:
        state = workflow.advance_simulation(
            request.profile_id,
            request.minutes,
            moisture_vwc=request.moisture_vwc,
            sensor_id=request.sensor_id,
        )
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="profile_not_found") from exc
    return {
        "simulation_now": workflow.store.now(),
        "recent_state": state,
        "simulated": True,
    }


@app.post("/v1/system/pause")
@locked
def pause_system(request: PauseRequest):
    if request.profile_id not in workflow.store.profiles:
        raise HTTPException(status_code=404, detail="profile_not_found")
    return workflow.pause_system(request.profile_id, request.reason, request.actor)


@app.post("/v1/system/resume")
@locked
def resume_system(request: ResumeRequest):
    try:
        return workflow.resume_system(request.profile_id, request.user_id)
    except (KeyError, SafetyError) as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


def run() -> None:
    import uvicorn

    uvicorn.run("app.api.server:app", host="127.0.0.1", port=8000, reload=False)
