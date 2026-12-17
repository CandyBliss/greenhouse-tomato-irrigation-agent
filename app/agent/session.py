"""Session state machine for multi-turn tasks.

诊断中 -> 待确认 -> 执行中 -> 结束 -> 待复核 -> 已复核
Any finished state can fall back to 诊断中 to start the next round. The language
model never sets the state; only tools and the precheck layer do.
"""

from __future__ import annotations

from app.core.models import ChatSession
from app.services.safety import SafetyError

TRANSITIONS: dict[str, set[str]] = {
    "诊断中": {"待确认"},
    "待确认": {"执行中", "诊断中"},
    "执行中": {"结束", "诊断中"},
    "结束": {"待复核", "诊断中"},
    "待复核": {"已复核", "诊断中"},
    "已复核": {"诊断中"},
}


def transition(session: ChatSession, to: str) -> None:
    if to == session.state:
        return
    if to not in TRANSITIONS.get(session.state, set()):
        raise SafetyError(f"session_transition_not_allowed:{session.state}->{to}")
    session.state = to  # type: ignore[assignment]


def back_to_diagnosis(session: ChatSession) -> None:
    if session.state in ("结束", "待复核", "已复核"):
        transition(session, "诊断中")
