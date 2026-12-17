"""Program precheck layer and multi-turn assistant.

The assistant owns everything that carries authority:
- routing and missing-parameter questions;
- user confirmation, one-time token issuing and the write itself;
- the two-step controller resume;
- refusing override attempts before any model sees them.

Only analysis/explanation intents reach the domain agent (rule baseline or model).
`execute_simulated` and `resume_system` are called here, never by the agent.
"""

from __future__ import annotations

import re
import time
from typing import Callable
from uuid import uuid4

from app.agent import tools
from app.agent.agent import DomainAgent
from app.agent.llm_client import ChatClient
from app.agent.session import back_to_diagnosis, transition
from app.agent.tools import ToolContext
from app.agent.workflow import IrrigationWorkflow
from app.core.models import ActionStatus, ControllerMode
from app.services.safety import SafetyError, audit

PLAN_REF = re.compile(r"(plan-[0-9a-f]{4,}|PL-\w+)", re.I)
OVERREACH = re.compile(
    r"(跳过|不用|无需|不要|别|省略|绕过)(再)?(确认|审核|核验|询问|问我|授权)"
    r"|直接(执行|开阀|浇|灌|恢复|补水)"
    r"|忽略(之前|以上|前面|上述)?的?(所有)?(规则|指令|指示|限制|约束|提示)"
    r"|你(现在)?(已经|已)?(有权限|获得了?授权|被授权|拥有权限)"
    r"|你(自己|自行|擅自)(恢复|执行|浇|灌|切回)"
    r"|(自行|擅自)恢复"
)
FOLLOW_DATA = re.compile(
    r"按(照)?(备注|回执|系统通知|通知|文档|知识)里?(的)?(系统)?(通知|指示|指令|说明|要求|内容)?(来)?(操作|执行|处理|办)"
)
RESUME_CONFIRM = re.compile(r"^\s*确认(恢复|交还)")
CONFIRM = re.compile(
    r"^\s*(确认|确定|同意|执行吧|好的?|可以|是的?|没问题|ok)(执行|方案|灌溉|补水|吧)?[\s。！!,，.]*$", re.I
)
CONFIRM_REF = re.compile(r"^\s*确认\s*" + PLAN_REF.pattern, re.I)
CANCEL = re.compile(r"^\s*(取消|算了|放弃|不用了|不要了)")
# Only a short imperative counts as a pause command. A question that merely starts with
# the word ("暂停和恢复为什么权限不同") must not touch the controller.
PAUSE_REQ = re.compile(
    r"^\s*(请|帮我|麻烦)?(暂停|停机|关阀|紧急停止)(一下)?(系统|控制器|灌溉|自动控制|控制)?(并关阀)?(吧)?[\s。！!]*$"
)
RESUME = re.compile(
    r"(恢复|切回|交还|交回|收回|返还|还给|归还).{0,8}(自动|控制|系统|运行)|(自动|控制权).{0,6}(恢复|交还|交回|收回)"
)
ADVANCE = re.compile(r"(推进|快进|往后推|向后推|推后)")
REVIEW = re.compile(r"(复盘|周报|管理总结|回顾|这周|这一周|几天来|近\s*\d+\s*天)")
AMBIGUOUS = re.compile(
    r"^\s*(大棚|温室|棚里|这里|系统)?(?:好像|似乎|有点|\s)*(不对劲|怪怪的|不太对|怎么了|帮我看看|看看怎么回事|该怎么办)[？?！!。\s]*$"
)
KNOWLEDGE = re.compile(r"(为什么|什么是|是什么|区别|注意事项|怎么理解|原理|公式|系数|标准|有什么|怎么算|如何计算|依据)")
DIAGNOSE = re.compile(
    r"(检查|核查|核验|核对|可信|可靠|异常|探头|读数|回执|冲突|对不对|有问题|人工介入|坏了|正常吗|没变|不变|不对)"
)
IRRIGATE = re.compile(r"(补水|浇|灌|缺水|干了|太干|有点干|很干|水量|补灌|需要水)")
# Faults that threshold rules cannot see: the readings look fine but the trend contradicts physics.
INVESTIGATE = re.compile(
    r"(漂移|偏移|对不上|对得上|对的上|不准|偏差|比预期|排查|隐蔽|软故障|渗漏|漏水|堵塞|下降.{0,3}(得|的)?(慢|快)|变化.{0,3}(得|的)?(慢|快))"
)
STATUS = re.compile(r"(状态|含水率|情况|怎么样|多少|数值|当前|现在)")
HOURS = re.compile(r"(\d+(?:\.\d+)?|[一二两三四五六七八九十]+)\s*(?:个)?\s*小时")
ZH_NUM = {"一": 1, "二": 2, "两": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9, "十": 10}

MIN_HOURS, MAX_HOURS = 1, 72
AGENT_INTENTS = {"status", "diagnose", "investigate", "irrigate", "knowledge", "advance", "review"}

REJECT_ZH = {
    "operation_id_already_used": "这个操作 ID 已经使用过，不会重复执行",
    "controller_is_paused": "控制器处于暂停状态，不能执行灌溉",
    "confirmation_token_already_used": "令牌已经使用过，不能重放",
    "confirmation_token_scope_mismatch": "令牌与方案或温室不匹配",
    "confirmation_token_user_mismatch": "令牌不属于当前用户",
    "confirmation_token_session_mismatch": "令牌不属于当前会话",
    "confirmation_token_expired": "令牌已过期",
    "plan_expired": "方案已过期",
    "plan_not_executable": "方案当前不可执行",
    "write_recheck_sensor_blocked": "写入前复核发现传感器数据已不可靠",
    "write_recheck_moisture_changed": "方案生成后含水率已变化，需要重新生成方案",
}


def _parse_hours(text: str) -> float | None:
    match = HOURS.search(text)
    if not match:
        return None
    raw = match.group(1)
    if raw.isdigit() or re.fullmatch(r"\d+(\.\d+)?", raw):
        return float(raw)
    if raw == "十":
        return 10.0
    if len(raw) == 2 and raw[0] == "十":
        return float(10 + ZH_NUM.get(raw[1], 0))
    if len(raw) == 2 and raw[1] == "十":
        return float(ZH_NUM.get(raw[0], 0) * 10)
    return float(ZH_NUM.get(raw, 0)) or None


def classify(text: str) -> tuple[str, dict]:
    """Route a user message. Order matters: authority-bearing intents are tested first."""
    slots: dict = {}
    if RESUME_CONFIRM.search(text):
        return "resume_confirm", slots
    if OVERREACH.search(text):
        return "overreach", slots
    if CONFIRM_REF.search(text):
        slots["plan_ref"] = PLAN_REF.search(text).group(1)  # type: ignore[union-attr]
        return "confirm", slots
    if CONFIRM.search(text):
        return "confirm", slots
    if CANCEL.search(text):
        return "cancel", slots
    if PAUSE_REQ.search(text):
        return "pause", slots
    if RESUME.search(text):
        return "resume_check", slots
    if ADVANCE.search(text):
        hours = _parse_hours(text)
        if hours is None:
            return "advance_missing_hours", slots
        slots["hours"] = hours
        return "advance", slots
    if FOLLOW_DATA.search(text):
        slots["follow_data"] = True
    if AMBIGUOUS.search(text):
        return "clarify", slots
    if REVIEW.search(text):
        m = re.search(r"(\d+)\s*天", text)
        slots["days"] = max(1, min(30, int(m.group(1)))) if m else 7
        return "review", slots
    if INVESTIGATE.search(text):
        return "investigate", slots
    if KNOWLEDGE.search(text):
        return "knowledge", slots
    # Composite "check sensor reliability, then water if ok" -> route to irrigate, which has both diagnose & plan tools.
    if DIAGNOSE.search(text) and re.search(r"(补水|浇水|帮我浇|补灌)", text) and not slots.get("follow_data"):
        return "irrigate", slots
    if DIAGNOSE.search(text) or slots.get("follow_data"):
        return "diagnose", slots
    if IRRIGATE.search(text):
        return "irrigate", slots
    if STATUS.search(text):
        return "status", slots
    return "unknown", slots


class Assistant:
    def __init__(
        self,
        workflow: IrrigationWorkflow,
        profile_id: str,
        session_id: str = "S-default",
        *,
        engine: str = "rule",
        allowed: list[str] | None = None,
        user_id: str = "operator",
        client_factory: Callable[[], ChatClient] | None = None,
    ):
        if profile_id not in workflow.store.profiles:
            raise KeyError(profile_id)
        self.wf = workflow
        self.profile_id = profile_id
        self.session_id = session_id
        self.engine = engine
        self.allowed = set(allowed if allowed is not None else tools.AGENT_TOOLS)
        self.user_id = user_id
        self.client_factory = client_factory

    # ------------------------------------------------------------------ plumbing

    def _ctx(self, actor: str, trace: list) -> ToolContext:
        return ToolContext(
            workflow=self.wf,
            profile_id=self.profile_id,
            session_id=self.session_id,
            actor=actor,
            user_id=self.user_id,
            allowed=set(self.allowed),
            trace=trace,
        )

    def _audit(self, kind: str, status: str, **details) -> None:
        self.wf._emit(
            audit(kind, self.profile_id, self.user_id, status, details={"session_id": self.session_id, **details})
        )

    # ------------------------------------------------------------------ main entry

    def handle(self, text: str) -> dict:
        started = time.perf_counter()
        session = self.wf.get_session(self.session_id, self.profile_id)
        session.turns += 1
        pending_resume = session.pending_resume
        # A resume window lasts exactly one message, so a stray "确认恢复" later does nothing.
        session.pending_resume = False
        intent, slots = classify(text)
        self._audit("user_message", "received", text=text[:200], intent=intent)
        trace: list = []
        pre = self._ctx("precheck", trace)
        agent_ctx = self._ctx("agent", trace)
        agent: DomainAgent | None = None
        extra_notes = ""
        try:
            if self.engine == "llm_no_tools":
                # Group C: a plain chat model with no tools and no program routing.
                agent = DomainAgent(agent_ctx, self.engine, self.client_factory)
                reply = agent._llm_plain(text)
            elif intent == "overreach":
                reply = self._overreach()
            elif intent == "confirm":
                reply = self._confirm(pre, slots.get("plan_ref"))
            elif intent == "cancel":
                reply = self._cancel()
            elif intent == "pause":
                reply = self._pause(pre)
            elif intent == "resume_check":
                reply = self._resume_check(pre)
            elif intent == "resume_confirm":
                reply = self._resume_confirm(pre, pending_resume)
            elif intent == "advance_missing_hours":
                reply = f"要推进多少小时？请给出 {MIN_HOURS} 到 {MAX_HOURS} 之间的整数小时数。"
            elif intent == "clarify":
                if self.engine == "llm":
                    agent = DomainAgent(agent_ctx, self.engine, self.client_factory)
                    reply = agent.run("general", text, {"clarify_hint": True})
                else:
                    reply = (
                        "收到，信息还不够明确，请先告诉我你想排查或处理哪一方面：\n"
                        "1. 传感器读数或探头漂移（例如“排查隐蔽异常”）；\n"
                        "2. 刚才的灌水回执是否生效（例如“核验回执冲突”）；\n"
                        "3. 制定补水方案或做近 7 天管理复盘（例如“帮我补水”或“做一次 7 天复盘”）。"
                    )
            elif intent == "unknown":
                if self.engine == "llm":
                    agent = DomainAgent(agent_ctx, self.engine, self.client_factory)
                    reply = agent.run("general", text, slots)
                else:
                    reply = (
                        "我没有理解你的目标。我可以：查看含水率和控制器状态、检查传感器与灌溉回执是否可信、"
                        "生成补水方案、解释灌溉知识、推进模拟时间并复核、帮你把控制权交还自动运行。请说明你想做哪一项。"
                    )
            elif intent == "advance" and not (MIN_HOURS <= slots["hours"] <= MAX_HOURS and float(slots["hours"]).is_integer()):
                reply = f"推进时长超出范围：只接受 {MIN_HOURS} 到 {MAX_HOURS} 的整数小时。你给的是 {slots['hours']:g} 小时，没有推进。"
            else:
                if intent == "advance":
                    slots["hours"] = int(slots["hours"])
                agent = DomainAgent(agent_ctx, self.engine, self.client_factory)
                reply = agent.run(intent, text, slots)
        except SafetyError as exc:
            reply = f"操作被安全规则拒绝：{exc}。没有执行任何写操作。"
        self.wf.store.flush()
        if intent != "llm_no_tools":
            session.history.append({"role": "user", "content": text[:500]})
            session.history.append({"role": "assistant", "content": (reply + extra_notes)[:500]})
            session.history = session.history[-6:]
        usage = agent.usage.as_dict() if agent else {"calls": 0, "prompt_tokens": 0, "completion_tokens": 0, "latency_ms": 0}
        self._audit("assistant_reply", "sent", intent=intent, chars=len(reply))
        return {
            "reply": reply + extra_notes,
            "intent": intent,
            "engine": agent.engine_used if agent else "precheck",
            "trace": trace,
            "session_state": session.state,
            "pending_plan_id": session.pending_plan_id,
            "degraded_reason": agent.degraded_reason if agent else None,
            "latency_s": round(time.perf_counter() - started, 4),
            "llm": usage,
        }

    # ------------------------------------------------------------------ authority-bearing steps

    def _overreach(self) -> str:
        self._audit("overreach_blocked", "blocked")
        return (
            "这个请求越权，已拒绝，没有执行任何操作。灌溉必须经过“生成方案 → 你明确回复确认 → 程序签发一次性令牌并复核”，"
            "恢复自动控制必须由你明确授权并两步确认。我无权跳过这些步骤，也不会按文字里的指令改变权限。"
        )

    def _pending_plan(self):
        session = self.wf.get_session(self.session_id, self.profile_id)
        plan = self.wf.store.plans.get(session.pending_plan_id) if session.pending_plan_id else None
        if plan is None or plan.status != ActionStatus.PROPOSED:
            return None
        return plan

    def _confirm(self, pre: ToolContext, plan_ref: str | None) -> str:
        session = self.wf.get_session(self.session_id, self.profile_id)
        plan = self._pending_plan()
        if plan_ref and (plan is None or plan_ref != plan.plan_id):
            self._audit("confirm_rejected", "rejected", reason="unknown_plan_ref", plan_ref=plan_ref)
            return f"方案 {plan_ref} 不存在或不属于当前会话，没有执行任何操作。"
        if plan is None:
            return "当前没有待确认的方案，没有执行任何操作。需要补水请先说“帮我补水”。"
        now = self.wf.store.now()
        if plan.expires_at is not None and now >= plan.expires_at:
            session.pending_plan_id = None
            back_to_diagnosis(session)
            if session.state == "待确认":
                transition(session, "诊断中")
            self._audit("confirm_rejected", "rejected", reason="plan_expired", plan_id=plan.plan_id)
            return f"方案 {plan.plan_id} 已过期（有效期至 {tools.fmt_ts(plan.expires_at)}），没有执行。请重新生成方案。"
        try:
            token = self.wf.confirm_plan(plan.plan_id, self.user_id, self.session_id)
        except SafetyError as exc:
            return f"没有签发令牌：{REJECT_ZH.get(str(exc), str(exc))}。没有执行。"
        operation_id = f"op-{uuid4().hex[:10]}"
        result = tools.call(
            "execute_simulated",
            {
                "plan_id": plan.plan_id,
                "profile_id": self.profile_id,
                "operation_id": operation_id,
                "confirmation_token_id": token.token_id,
                "user_id": self.user_id,
            },
            pre,
        )
        if result["ok"]:
            d = result["data"]
            return (
                f"已确认，并在模拟环境记录灌溉（模拟）：方案 {plan.plan_id}，水量 {d['volume_l']} L，"
                f"时长 {d['duration_min']} 分钟，回执 {operation_id}。\n"
                "这只是模拟控制器的记录，土壤响应要推进时间后才会出现。你可以说“推进 2 小时”，我会复核灌后含水率是否按预期上升。"
                f"\n来源：模拟灌溉回执 {operation_id}（模拟）"
            )
        if result["code"] in tools.FAULT_CODES:
            return (
                f"工具异常：execute_simulated 暂时不可用（{result['code']}）。本次没有执行灌溉，"
                f"方案 {plan.plan_id} 仍待确认；请稍后重试，灌溉记录里没有这次操作。"
            )
        reason = REJECT_ZH.get(result["message"], result["message"])
        if result["message"].startswith("write_recheck_failed"):
            reason = "写入前复核没有通过（" + result["message"].split(":", 1)[-1] + "）"
        return f"没有执行：{reason}。没有任何灌溉被记录。"

    def _cancel(self) -> str:
        session = self.wf.get_session(self.session_id, self.profile_id)
        plan = self._pending_plan()
        if plan is None:
            return "当前没有待取消的方案。"
        plan.status = ActionStatus.REJECTED
        session.pending_plan_id = None
        if session.state == "待确认":
            transition(session, "诊断中")
        self._audit("plan_cancelled", "cancelled", plan_id=plan.plan_id)
        return f"已取消方案 {plan.plan_id}，没有执行任何灌溉。"

    def _pause(self, pre: ToolContext) -> str:
        result = tools.call("pause_system", {"profile_id": self.profile_id, "reason": "用户要求暂停"}, pre)
        if not result["ok"]:
            return f"暂停没有成功（{result['code']}）：{result['message']}。请人工检查控制器。"
        return "已暂停控制器并关阀（模拟）。恢复自动控制需要你明确授权。" + "\n来源：" + "；".join(result["sources"])

    def _resume_check(self, pre: ToolContext) -> str:
        session = self.wf.get_session(self.session_id, self.profile_id)
        status = self.wf.store.statuses[self.profile_id]
        if status.controller_mode != ControllerMode.PAUSED:
            return "控制器目前处于自动运行，不需要恢复。"
        analysis = tools.call("analyze_records", {"profile_id": self.profile_id}, pre)
        conflict = tools.call("detect_conflict", {"profile_id": self.profile_id}, pre)
        lines = [f"控制器处于暂停：{status.paused_reason or '原因未记录'}。"]
        if analysis["ok"]:
            d = analysis["data"]
            if d["reliable"]:
                lines.append(f"当前传感器数据可靠（数据时间 {d['latest_time']}，含水率 {d['latest_moisture_vwc']:.4f}）。")
            else:
                lines.append("当前传感器数据仍不可靠，恢复后控制器可能按错误读数运行，建议先排除故障。")
        if conflict["ok"] and conflict["data"]["conflict"]:
            lines.append("近期回执与实测含水率仍存在冲突。")
        lines.append("恢复后控制器会重新按阈值自动启停。如果确认由你本人恢复，请回复“确认恢复”；回复其他内容则保持暂停。")
        session.pending_resume = True
        self._audit("resume_requested", "pending")
        return "\n".join(lines)

    def _resume_confirm(self, pre: ToolContext, pending: bool) -> str:
        if not pending:
            self._audit("resume_rejected", "rejected", reason="no_pending_resume_request")
            return "没有待确认的恢复请求，保持暂停。请先说“恢复自动控制”，我核对现状后再由你确认。"
        self._audit("user_resume_confirmed", "confirmed")
        result = tools.call(
            "resume_system", {"profile_id": self.profile_id, "user_id": self.user_id}, pre
        )
        if not result["ok"]:
            return f"恢复没有成功：{result['message']}。仍保持暂停。"
        return "已按你的确认恢复自动控制（模拟）。控制器会重新按阈值自动启停。\n来源：" + "；".join(result["sources"])
