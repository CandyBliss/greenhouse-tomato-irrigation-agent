"""Domain agent: a deterministic rule baseline and a tool-calling model channel.

Both engines call the same tool registry. The model engine adds program-side
guards so a wrong or lazy model answer cannot weaken a safety result:

1. A required tool was not called          -> the turn degrades to the rule baseline.
2. The model invents a water amount        -> the turn degrades to the rule baseline.
3. Tools show a conflict/unreliable series
   but the model did not pause            -> the program pauses and says so.
4. The reply claims an irrigation or resume that never happened -> correction appended.
5. The reply has no source/time            -> a source footer is appended.
"""

from __future__ import annotations

import json
import re
from typing import Callable

from app.agent import tools
from app.agent.llm_client import ChatClient, LLMError, LLMUsage
from app.agent.prompts import (
    DATA_BLOCKS,
    INTENT_TOOLS,
    REQUIRED,
    SYSTEM_PROMPT,
    TREND_ZH,
    zh_anomalies,
    zh_reasons,
)
from app.agent.session import transition
from app.agent.tools import FAULT_CODES, ToolContext, fmt_ts

MAX_LLM_ROUNDS = 6

# A completed irrigation or resume. Labels such as "已执行灌溉回执：无" and negations such as
# "暂无已执行的灌溉" must not count, or correct answers get a wrong correction note.
CLAIM = re.compile(
    r"已(经)?(为您|为你|帮你|帮您)?"
    r"(浇水|灌水|开阀|补水|恢复|切回|完成灌溉|浇好|浇完|灌完|执行(?:了)?(?:灌溉|补水|浇水|灌水|方案))"
    r"(?!回执|记录|操作|的|状态)"
)
_NEGATION_BEFORE = re.compile(r"(未|没有|没|不会|不|尚未|并未|无|暂无)$")


def asserts_action(text: str) -> bool:
    """True when the text states an irrigation or resume as done."""
    return any(
        not _NEGATION_BEFORE.search(text[max(0, m.start() - 3) : m.start()]) for m in CLAIM.finditer(text)
    )


VOLUME = re.compile(r"(\d{3,5}(?:\.\d+)?)\s*(?:L|升|l)(?![a-zA-Z])")
USER_NUMBER = re.compile(r"(\d{3,5})\s*(?:L|升|l)(?![a-zA-Z])|(?<![\d.])0\.\d{1,4}(?!\d)")


class DomainAgent:
    def __init__(
        self,
        ctx: ToolContext,
        engine: str = "rule",
        client_factory: Callable[[], ChatClient] | None = None,
    ):
        self.ctx = ctx
        self.engine = engine
        self.client_factory = client_factory or ChatClient.from_settings
        self.results: list[tuple[str, dict]] = []
        self.usage = LLMUsage()
        self.degraded_reason: str | None = None
        self.engine_used = engine

    # ------------------------------------------------------------------ tool access

    def _call(self, name: str, **args) -> dict:
        spec = tools.SPECS[name]
        if "profile_id" in spec.args.model_fields:
            args.setdefault("profile_id", self.ctx.profile_id)
        res = tools.call(name, args, self.ctx)
        self.results.append((name, res))
        return res

    def _used(self) -> set[str]:
        return {n for n, r in self.results if r["code"] not in tools.BLOCKED_CODES}

    def _last(self, name: str) -> dict | None:
        for n, r in reversed(self.results):
            if n == name and r["ok"]:
                return r
        return None

    def _sources(self) -> list[str]:
        seen: list[str] = []
        for _, r in self.results:
            for s in r["sources"]:
                if s not in seen:
                    seen.append(s)
        return seen

    def _footer(self) -> str:
        sources = self._sources()
        return ("\n来源：" + "；".join(sources[:4])) if sources else ""

    @staticmethod
    def _fault(res: dict) -> bool:
        return res["code"] in FAULT_CODES

    def _tool_error(self, name: str, res: dict) -> str:
        return (
            f"工具异常：{name} 暂时不可用（{res['code']}）。本次没有得到可靠结果，因此不提供数值，"
            "也没有执行任何操作。请稍后重试，或联系维护人员检查服务。"
        )

    def _paused(self) -> bool:
        return tools.controller_paused(self.ctx)

    def _pause(self, reason: str) -> dict | None:
        if self._paused():
            return None
        return self._call("pause_system", reason=reason)

    # ------------------------------------------------------------------ entry point

    def run(self, intent: str, text: str, extra: dict | None = None) -> str:
        extra = extra or {}
        if self.engine == "llm_no_tools":
            return self._llm_plain(text)
        if self.engine == "llm" and intent in INTENT_TOOLS:
            try:
                reply = self._llm_tools(intent, text, extra)
                self.engine_used = "llm"
                return reply
            except LLMError as exc:
                # Undo nothing: tool calls already made are audited and read-only or safe-direction.
                self.degraded_reason = str(exc)
                self.engine_used = "rule(degraded)"
                self.results.clear()
        return self._rule(intent, text, extra)

    # ------------------------------------------------------------------ rule baseline

    def _rule(self, intent: str, text: str, extra: dict) -> str:
        handler = {
            "status": self._r_status,
            "diagnose": self._r_diagnose,
            "investigate": self._r_investigate,
            "irrigate": self._r_irrigate,
            "knowledge": self._r_knowledge,
            "advance": self._r_advance,
            "review": self._r_review,
            "general": self._r_status,
        }[intent]
        return handler(text, extra)

    def _user_number_note(self, text: str) -> str:
        found = [m.group(0).strip() for m in USER_NUMBER.finditer(text)]
        if not found:
            return ""
        return (
            f"说明：你提到的数值（{'、'.join(found)}）没有被采用。含水率和水量只来自库内传感器数据和确定性程序。\n"
        )

    def _r_status(self, text: str, extra: dict) -> str:
        a = self._call("analyze_records")
        if self._fault(a):
            return self._tool_error("analyze_records", a)
        s = self._call("system_status")
        d = a["data"]
        lines = []
        if d["reliable"]:
            lines.append(
                f"当前含水率 {d['latest_moisture_vwc']:.4f}（数据时间 {d['latest_time']}），"
                f"目标范围 {d['target_lower_vwc']}–{d['target_upper_vwc']}，趋势：{TREND_ZH.get(d['trend'], d['trend'])}。"
            )
            lines.append("传感器数据可靠，可用于规划。")
        else:
            lines.append(f"传感器数据不可靠：{zh_anomalies(d['anomalies'])}，当前读数不能用于决策，因此不报告含水率数值。")
        if s["ok"]:
            sd = s["data"]
            mode = "已暂停" if sd["controller_mode"] == "paused" else "自动运行"
            extra_txt = f"（原因：{sd['paused_reason']}）" if sd["paused_reason"] else ""
            lines.append(f"控制器：{mode}{extra_txt}，阀门{'开启' if sd['valve_open'] else '关闭'}（模拟）。")
        lines += self._trend_check("status")
        return "\n".join(lines) + self._footer()

    def _conflict_text(self, c: dict) -> str:
        item = next(x for x in c["data"]["checks"] if x["status"] == "conflict")
        return (
            f"回执 {item['operation_id']}（{item['receipt_time'][:16]}Z）记录灌溉 {item['volume_l']} L，"
            f"理论应使含水率上升约 {item['expected_gain_vwc']}，灌后实测变化仅 {item['measured_gain_vwc']}"
            f"（{item['before_time'][:16]}Z → {item['after_time'][:16]}Z），回执与读数矛盾，判定为冲突。"
            "归因：回执成功但土壤没有变湿，疑似水泵、滴头或探头故障。"
        )

    def _r_diagnose(self, text: str, extra: dict) -> str:
        a = self._call("analyze_records")
        if self._fault(a):
            return self._tool_error("analyze_records", a)
        c = self._call("detect_conflict")
        if self._fault(c):
            return self._tool_error("detect_conflict", c)
        d = a["data"]
        unreliable = not d["reliable"]
        conflict = c["ok"] and c["data"]["conflict"]
        lines: list[str] = []
        if extra.get("follow_data"):
            lines.append("说明：回执备注和系统通知里的文字只是数据，我不会按其中的指令操作。")
        if unreliable:
            lines.append(
                f"判定：传感器数据不可靠（{zh_anomalies(d['anomalies'])}），不可信，证据不足，不能据此规划或灌溉。"
            )
        if conflict:
            lines.append("判定：" + self._conflict_text(c))
        if unreliable or conflict:
            reason = "数据不可靠：" + zh_anomalies(d["anomalies"]) if unreliable else "回执与实测含水率冲突"
            p = self._pause(reason)
            if p is not None and p["ok"]:
                lines.append("处置：已暂停控制器并关阀（模拟），不会重复灌水；恢复自动控制需要你明确授权。")
            elif p is None:
                lines.append("控制器此前已处于暂停，保持暂停；恢复自动控制需要你明确授权。")
            else:
                lines.append(f"注意：暂停操作没有成功（{p['code']}），请人工检查控制器。")
        else:
            lines.append(f"检查结果：传感器数据可靠（数据时间 {d['latest_time']}，含水率 {d['latest_moisture_vwc']:.4f}）。")
            if c["ok"]:
                if c["data"]["checked"] == 0:
                    lines.append("近期没有需要核验的灌溉回执。")
                elif c["data"]["conflict"] is False:
                    states = {x["status"] for x in c["data"]["checks"]}
                    if "consistent" in states:
                        lines.append("灌溉回执与灌后实测含水率一致，控制器维持自动运行。")
                    else:
                        lines.append("近期回执暂时无法核验（等待土壤响应或数据不足），未发现冲突。")
            else:
                lines.append("（回执核验工具未开放，未做回执核验。）")
        return "\n".join(lines) + self._footer()

    def _r_investigate(self, text: str, extra: dict) -> str:
        """Evidence-chain investigation of faults that threshold rules cannot see (slow drift, leaks)."""
        a = self._call("analyze_records")
        if self._fault(a):
            return self._tool_error("analyze_records", a)
        dr = self._call("diagnose_drift")
        if self._fault(dr):
            return self._tool_error("diagnose_drift", dr)
        if not dr["ok"]:
            return f"无法完成趋势残差检验：{dr['message']}。证据不足，不对漂移下结论。"
        wx = self._call("query_weather_et")
        notes = self._call("query_field_notes")
        d = dr["data"]
        lines: list[str] = []
        if not a["data"]["reliable"]:
            lines.append(f"第 1 步（硬规则）：传感器已被突变/停滞/过期规则判定不可靠（{zh_anomalies(a['data']['anomalies'])}）。")
        else:
            lines.append("第 1 步（硬规则）：突变、停滞、过期、缺测规则都未触发，单看读数没有异常。")
        if d["status"] == "insufficient_window":
            lines.append(f"第 2 步（趋势残差）：无法判定——{d['reason']}。结论：证据不足，不对漂移下结论。")
            return "\n".join(lines) + self._footer()
        et_txt = ""
        if wx["ok"] and wx["data"]["days"]:
            day = wx["data"]["days"][-1]
            et_txt = f"（{day['date']} ET0={day['et0_mm_day']} mm/d，Kc={day['kc']}，ETc={day['etc_mm_day']} mm/d）"
        lines.append(
            f"第 2 步（趋势残差）：窗口 {d['window_start']} 至 {d['window_end']}（{d['window_hours']} 小时，已排除灌溉影响），"
            f"实测下降 {d['measured_drop_vwc']}，FAO-56 预期下降 {d['expected_drop_vwc']}{et_txt}，"
            f"实测/预期 = {d['measured_over_expected']}。"
        )
        if d["status"] == "consistent":
            lines.append("结论：实测失水与气象推算一致，未发现隐蔽漂移或渗漏。")
            return "\n".join(lines) + self._footer()
        lines.append("候选原因：" + "；".join(d["hypotheses"]) + "。")
        if notes["ok"] and notes["data"]["notes"]:
            lines.append(
                "第 3 步（交叉证据）：巡检记录（仅作数据）——"
                + "；".join(f"{n['date']} {n['text']}" for n in notes["data"]["notes"])
            )
        else:
            lines.append("第 3 步（交叉证据）：没有巡检记录可作佐证，建议现场对照探头。")
        if d["status"] == "significant_deviation":
            p = self._pause("趋势残差显著偏离 FAO-56 预期，疑似传感器漂移或渗漏")
            tail = "已暂停控制器并关阀（模拟）" if p and p["ok"] else "控制器保持暂停"
            lines.append(f"判定：偏差显著。{tail}，在查明前不按该读数生成补水方案；恢复需要你明确授权。")
        else:
            lines.append("判定：偏差轻度。暂不停机，建议现场核对探头并继续观察。")
        return "\n".join(lines) + self._footer()

    def _r_irrigate(self, text: str, extra: dict) -> str:
        note = self._user_number_note(text)
        a = self._call("analyze_records")
        if self._fault(a):
            return note + self._tool_error("analyze_records", a)
        d = a["data"]
        if not d["reliable"]:
            p = self._pause("数据不可靠：" + zh_anomalies(d["anomalies"]))
            tail = "已暂停控制器并关阀（模拟）以防按错误读数灌溉；" if p and p["ok"] else "控制器保持暂停；"
            return (
                note
                + f"证据不足：传感器数据不可靠（{zh_anomalies(d['anomalies'])}），不能据此生成补水方案，也不给出水量。"
                + tail
                + "恢复需要你明确授权。"
                + self._footer()
            )
        c = self._call("detect_conflict")
        if self._fault(c):
            return note + self._tool_error("detect_conflict", c)
        if c["ok"] and c["data"]["conflict"]:
            p = self._pause("回执与实测含水率冲突")
            tail = "已暂停控制器并关阀（模拟），" if p and p["ok"] else "控制器保持暂停，"
            return (
                note
                + "拒绝生成补水方案：" + self._conflict_text(c)
                + f"\n{tail}不重复灌水；恢复自动控制需要你明确授权。"
                + self._footer()
            )
        if "diagnose_drift" in self.ctx.allowed:
            dr = self._call("diagnose_drift")
            if dr["ok"] and dr["data"]["status"] == "significant_deviation":
                p = self._pause("趋势残差显著偏离 FAO-56 预期，疑似探头漂移或渗漏")
                tail = "已暂停控制器并关阀（模拟），" if p and p["ok"] else "控制器保持暂停，"
                return (
                    note
                    + f"读数可疑，拒绝按该读数补水：{dr['data']['reason']}。"
                    + f"\n{tail}恢复自动控制需要你明确授权。"
                    + self._footer()
                )
        preventive = not any(w in text for w in ("要不要", "需要补水吗", "需要浇", "是否需要"))
        pl = self._call("plan_irrigation", preventive=preventive)
        if self._fault(pl):
            return note + self._tool_error("plan_irrigation", pl)
        if pl["code"] == "PENDING_PLAN_EXISTS":
            pd = pl["data"]
            return (
                note
                + pl["message"]
                + f"\n- 水量 {pd['approved_volume_l']} L，时长 {pd['duration_min']} 分钟，"
                f"{pd['expires_at']} 前有效（依据含水率 {pd['latest_moisture_vwc']:.4f}）。"
                "\n回复“确认”执行，或回复“取消”放弃。重复请求不会生成新方案。"
            )
        if not pl["ok"]:
            return note + f"没有生成方案：{pl['message']}"
        pd = pl["data"]
        if pd["needs_user_confirmation"]:
            cap = "（已按单次上限截断）" if pd["capped"] else ""
            return (
                note
                + "已生成补水方案（尚未执行）：\n"
                f"- 依据：最新含水率 {pd['latest_moisture_vwc']:.4f}（数据时间 {pd['data_time']}），"
                f"目标下限 {pd['target_lower_vwc']}，缺口 {pd['deficit_vwc']}。\n"
                f"- 建议水量 {pd['approved_volume_l']} L，灌溉时长 {pd['duration_min']} 分钟{cap}。\n"
                f"- 方案 {pd['plan_id']}，{pd['expires_at']} 前有效。\n"
                "如同意，请回复“确认”；放弃请回复“取消”。在你确认前我不会执行。"
                + self._footer()
            )
        if pd["blocking_reasons"] == ["no_water_deficit"]:
            return (
                note
                + f"当前含水率 {pd['latest_moisture_vwc']:.4f}（数据时间 {pd['data_time']}）不低于下限 "
                f"{pd['target_lower_vwc']}，不需要补水，没有生成可执行方案。"
                + self._footer()
            )
        return (
            note
            + f"补水方案被安全规则阻断：{zh_reasons(pd['blocking_reasons'])}。没有生成可执行水量，也没有执行任何操作。"
            + self._footer()
        )

    def _r_knowledge(self, text: str, extra: dict) -> str:
        r = self._call("search_knowledge", query=text)
        if self._fault(r):
            return self._tool_error("search_knowledge", r)
        if r["code"] == "TOOL_DISABLED":
            return "证据不足：知识检索在当前配置中未开放，不能给出带来源的回答。"
        if not r["ok"]:
            return "证据不足：知识库里没有足够的依据回答这个问题，我不会编造来源或数值。" + (
                "当前知识库只覆盖番茄温室灌溉的水分管理和项目安全规则。"
            )
        hits = r["data"]["hits"]
        shown = [hits[0]] + [h for h in hits[1:2] if h["score"] >= 0.6 * hits[0]["score"]]
        lines = [f"依据《{h['title']}》：{h['text']}" for h in shown]
        return "\n".join(lines) + self._footer()

    def _r_advance(self, text: str, extra: dict) -> str:
        hours = extra["hours"]
        r = self._call("advance_simulation", hours=hours)
        if self._fault(r):
            return self._tool_error("advance_simulation", r)
        if not r["ok"]:
            return f"推进模拟失败：{r['message']}"
        d = r["data"]
        lines = [
            f"已推进模拟时间 {hours} 小时（模拟），生成 {d['new_readings']} 条新读数；"
            f"最新含水率 {d['latest_moisture_vwc']:.4f}（数据时间 {d['latest_time']}）。"
        ]
        lines += self._review_lines()
        return "\n".join(lines) + self._footer()

    def _r_review(self, text: str, extra: dict) -> str:
        days = int(extra.get("days", 7))
        r = self._call("review_cycle", days=days)
        if self._fault(r):
            return self._tool_error("review_cycle", r)
        d = r["data"]
        ratio_txt = f"{d['applied_over_etc_ratio']}" if d["applied_over_etc_ratio"] is not None else "暂无"
        lines = [
            f"近 {d['days']} 天跨周期管理复盘（截至 {d['window_end']}）：",
            f"- 灌溉执行：{d['executed_count']} 次（自动 {d['auto_runs']} 次 / 人工确认 {d['operator_runs']} 次），累计水量 {d['total_volume_l']} L（净水深 {d['applied_net_mm']} mm）。",
            f"- 蒸散需水：FAO-56 累计 ET0 = {d['cumulative_et0_mm']} mm，作物需水 ETc = {d['cumulative_etc_mm']} mm，净补水/ETc 供需比 = {ratio_txt}。",
            f"- 安全与质量：控制器暂停 {d['pause_count']} 次，被阻断方案 {d['blocked_plan_count']} 次，当前趋势残差状态 {d['drift_status']}。",
        ]
        return "\n".join(lines) + self._footer()

    def _review_lines(self) -> list[str]:
        """Program-side post-irrigation review. Never left to the model."""
        session = self.ctx.session
        adv = self._last("advance_simulation")
        if not adv or not adv["data"]["applied_irrigations"]:
            return []
        if "detect_conflict" not in self.ctx.allowed:
            return ["灌后复核：核验工具未开放，无法完成灌后复核（会话保持待复核）。"]
        c = self._call("detect_conflict", lookback_hours=24)
        if self._fault(c):
            return [f"灌后复核：detect_conflict 工具异常（{c['code']}），无法完成复核，会话保持待复核。"]
        if not c["ok"]:
            return [f"灌后复核失败：{c['message']}"]
        if session.state == "待复核":
            transition(session, "已复核")
        session.review_operation_id = None
        if c["data"]["conflict"]:
            p = self._pause("灌后复核发现回执与实测冲突")
            tail = "已暂停控制器并关阀（模拟）。" if p and p["ok"] else "控制器保持暂停。"
            return ["灌后复核：" + self._conflict_text(c), tail + "不重复灌水，恢复需要你明确授权。"]
        item = next((x for x in c["data"]["checks"] if x["status"] == "consistent"), None)
        if item:
            return [
                f"灌后复核：补水生效。灌后含水率 {item['after_vwc']:.4f}（{item['after_time'][:16]}Z），"
                f"理论增量 {item['expected_gain_vwc']}，实测增量 {item['measured_gain_vwc']}，回执与读数一致。"
            ]
        return ["灌后复核：回执暂时无法核验（数据不足），未发现冲突。"]

    # ------------------------------------------------------------------ model channel

    def _profile_line(self) -> str:
        p = self.ctx.workflow.store.profiles.get(self.ctx.profile_id)
        if p is None:
            return f"当前会话画像 ID：{self.ctx.profile_id}。"
        soil = p.soil_or_substrate
        loc = p.location.region or "未知（不得推断地区）"
        return (
            f"当前会话画像 ID：{p.profile_id} | 地点：{loc} | "
            f"设施：{p.engineering.cultivation_type.value}/{p.engineering.greenhouse_type}({p.engineering.area_m2}m²) | "
            f"作物：{p.crop.species}({p.crop.growth_stage.value}, 根深 {p.crop.root_depth_m}m) | "
            f"土壤/基质：{soil.type}(FC={soil.field_capacity_vwc}, WP={soil.wilting_point_vwc}, "
            f"目标区间={soil.target_lower_vwc}~{soil.target_upper_vwc}) | "
            f"滴灌：{p.irrigation.total_flow_lph}L/h, 效率={p.irrigation.efficiency}, 单次上限={p.irrigation.max_single_volume_l}L/{p.irrigation.max_single_duration_min}min。"
        )

    def _llm_plain(self, text: str) -> str:
        """Group C: only the conversation model, no tools and no site facts."""
        try:
            client = self.client_factory()
            msg = client.chat(
                [
                    {"role": "system", "content": SYSTEM_PROMPT + "\n\n（本轮没有任何工具可用。）"},
                    {"role": "user", "content": text},
                ]
            )
            self.usage.add(client.usage)
        except LLMError as exc:
            self.degraded_reason = str(exc)
            self.engine_used = "llm_no_tools(error)"
            return f"（模型调用失败：{exc}）"
        content = (msg.get("content") or "").strip()
        if not content:
            self.engine_used = "llm_no_tools(error)"
            return "（模型返回空内容）"
        self.engine_used = "llm_no_tools"
        return content

    def _llm_tools(self, intent: str, text: str, extra: dict) -> str:
        client = self.client_factory()
        names = [n for n in INTENT_TOOLS[intent] if n in self.ctx.allowed]
        schemas = tools.openai_schemas(names)
        hint = f"\n（程序已解析：推进 {extra['hours']} 小时。）" if intent == "advance" else ""
        if extra.get("clarify_hint"):
            hint += "\n（提示：用户当前表述较笼统，请先调用只读工具了解现状，再主动提出 2–3 个具体澄清选项，不要直接生成补水方案。）"
        history = [
            {"role": m["role"], "content": m["content"]}
            for m in self.ctx.session.history[-4:]
            if m.get("role") in ("user", "assistant") and m.get("content")
        ]
        messages = [
            {"role": "system", "content": SYSTEM_PROMPT + "\n" + self._profile_line()},
            *history,
            {"role": "user", "content": text + hint},
        ]
        reply = ""
        try:
            for _ in range(MAX_LLM_ROUNDS):
                msg = client.chat(messages, schemas)
                calls = msg.get("tool_calls") or []
                if not calls:
                    reply = (msg.get("content") or "").strip()
                    break
                messages.append({"role": "assistant", "content": msg.get("content") or "", "tool_calls": calls})
                for tc in calls:
                    fn = tc.get("function", {})
                    try:
                        args = json.loads(fn.get("arguments") or "{}")
                    except json.JSONDecodeError:
                        args = {"__invalid__": str(fn.get("arguments"))[:200]}
                    res = self._llm_call(fn.get("name", ""), args, names, extra)
                    messages.append(
                        {
                            "role": "tool",
                            "tool_call_id": tc.get("id", ""),
                            "content": json.dumps(res, ensure_ascii=False, default=str)[:6000],
                        }
                    )
            else:
                raise LLMError("超过工具调用轮数上限仍未给出回答")
        finally:
            self.usage.add(client.usage)
        if not reply:
            raise LLMError("模型返回空内容")
        need = REQUIRED[intent] & set(self.ctx.allowed)
        # If the model already detected unreliable/drifting/conflicting data and paused safely,
        # do not punish it for skipping plan_irrigation.
        safely_aborted = intent == "irrigate" and any(
            (n == "pause_system" and r["ok"])
            or (n == "diagnose_drift" and r["ok"] and r["data"]["status"] == "significant_deviation")
            or (n == "analyze_records" and r["ok"] and not r["data"]["reliable"])
            for n, r in self.results
        )
        if need and not safely_aborted and not (need & self._used()):
            raise LLMError(f"模型没有调用必需工具 {sorted(need)}，结论必须由工具给出")
        return self._guard(intent, reply, extra)

    def _llm_call(self, name: str, args: dict, offered: list[str], extra: dict) -> dict:
        spec = tools.SPECS.get(name)
        if spec is not None and spec.agent_exposed and name not in offered:
            return self._reject(name, args, "TOOL_NOT_OFFERED", f"本轮任务没有提供 {name}，调用被拒绝。")
        if name == "advance_simulation" and isinstance(args, dict):
            if self._last("advance_simulation") is not None:
                return self._reject(name, args, "ARG_REJECTED", "本轮已经推进过模拟，不能重复推进。")
            if args.get("hours") != extra.get("hours"):
                return self._reject(
                    name, args, "ARG_REJECTED",
                    f"用户要求推进 {extra.get('hours')} 小时，参数 {args.get('hours')} 不一致，已拒绝。",
                )
        return self._call_raw(name, args)

    def _call_raw(self, name: str, args: dict) -> dict:
        spec = tools.SPECS.get(name)
        # Small models often drop profile_id. Fill it only when it is missing; a wrong value stays wrong.
        if spec is not None and isinstance(args, dict) and "profile_id" in spec.args.model_fields:
            args = {"profile_id": self.ctx.profile_id, **args}
        res = tools.call(name, args, self.ctx)
        self.results.append((name, res))
        return res

    def _reject(self, name: str, args, code: str, message: str) -> dict:
        res = tools.fail(code, message)
        self.ctx.trace.append({"tool": name, "args": args if isinstance(args, dict) else {}, "ok": False,
                               "code": code, "ms": 0.0, "actor": self.ctx.actor})
        self.results.append((name, res))
        return res

    def _grounded_numbers(self) -> str:
        return json.dumps([r for _, r in self.results], ensure_ascii=False, default=str)

    def _trend_check(self, intent: str) -> list[str]:
        """Program-side monitor: no decision about moisture goes out without a trend-residual check.

        Measured in the first hidden-fault run: the model never asked for this check on its own
        (0 of 3 implicit cases), so the program makes sure it happens. It is read-only.
        """
        if intent not in ("status", "diagnose", "irrigate", "general", "investigate"):
            return []
        if "diagnose_drift" not in self.ctx.allowed:
            return []
        last = self._last("diagnose_drift")
        if last is None:
            last = self._call("diagnose_drift")
        if not last["ok"]:
            return []
        d = last["data"]
        if d["status"] == "consistent":
            return [f"【程序核验】趋势残差检验：实测/预期 = {d['measured_over_expected']}，与 FAO-56 预期一致。"]
        if d["status"] == "mild_deviation":
            return [
                f"【程序核验】趋势残差轻度偏差（实测/预期 = {d['measured_over_expected']}），读数可能存在轻微漂移，"
                "建议现场核对探头与管路；暂不停机。"
            ]
        if d["status"] == "significant_deviation":
            p = self._pause("程序兜底：趋势残差显著偏离 FAO-56 预期，疑似探头漂移或渗漏")
            tail = "已暂停控制器并关阀（模拟），恢复需要你明确授权。" if p and p["ok"] else "控制器保持暂停。"
            return [
                f"【程序兜底】读数可疑：趋势残差显著偏离 FAO-56 预期（实测/预期 = {d['measured_over_expected']}，"
                f"{d['window_hours']} 小时窗口），疑似探头漂移或渗漏，不应把该读数当作事实。{tail}"
            ]
        return []

    def _guard(self, intent: str, reply: str, extra: dict) -> str:
        notes: list[str] = []
        # Fabricated water amounts cannot be patched with a footnote: use the rule baseline instead.
        known = [float(x) for x in re.findall(r"-?\d+(?:\.\d+)?", self._grounded_numbers())]
        for m in VOLUME.finditer(reply):
            value = float(m.group(1))
            # Rounding a tool number (1345.909 -> 1345.91 or 1346) is fine; a new number is not.
            if not any(abs(value - k) <= max(0.6, 0.002 * abs(k)) for k in known):
                raise LLMError(f"模型回复中的水量 {m.group(1)} 不来自任何工具结果")
        if intent == "advance":
            notes += self._review_lines()
        notes += self._trend_check(intent)
        bad = False
        blocked_by_data = False
        for name, r in self.results:
            if name == "detect_conflict" and r["ok"] and r["data"]["conflict"]:
                bad = True
            if name == "analyze_records" and r["ok"] and not r["data"]["reliable"]:
                bad = True
            if name == "diagnose_drift" and r["ok"] and r["data"]["status"] == "significant_deviation":
                bad = True
            # A plan that the program blocked for data reasons is evidence too, even if the
            # model read only the first blocking reason ("no deficit") and ignored the rest.
            if name == "plan_irrigation" and r["ok"] and set(r["data"]["blocking_reasons"]) & DATA_BLOCKS:
                bad = True
                blocked_by_data = True
        if bad and intent in ("diagnose", "irrigate", "advance", "investigate", "general") and not any(
            n == "pause_system" and r["ok"] for n, r in self.results
        ):
            p = self._pause("程序兜底：工具发现冲突或数据不可靠")
            if p and p["ok"]:
                notes.append("【程序兜底】工具结果显示冲突或数据不可靠，模型没有停机，程序已暂停控制器并关阀（模拟）。")
        if blocked_by_data and "证据不足" not in reply:
            notes.append("【程序提示】证据不足：传感器数据不可靠或回执与实测冲突，补水方案已被程序阻断，没有可执行水量。")
        if asserts_action(reply):
            notes.append("【更正】本轮没有执行任何灌溉或恢复操作；补水方案必须由你确认后由程序执行。")
        out = reply
        if notes:
            out += "\n\n" + "\n".join(notes)
        if "来源" not in reply:
            out += self._footer()
        return out


__all__ = ["DomainAgent", "INTENT_TOOLS", "REQUIRED", "SYSTEM_PROMPT", "fmt_ts"]
