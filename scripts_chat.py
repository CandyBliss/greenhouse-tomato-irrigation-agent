"""Talk to the agent in a terminal, on any reproducible scenario.

    uv run python scripts_chat.py --scenario conflict
    uv run python scripts_chat.py --case substrate_case_cocopeat --scenario dry --engine rule
    uv run python scripts_chat.py --scenario dry --pump-fault      # receipt succeeds, soil does not respond

Type a message and press Enter. Empty line or Ctrl-C quits. Nothing here touches real hardware.
"""

from __future__ import annotations

import argparse
import sys

from app.agent.assistant import Assistant
from app.scenarios import CASE_IDS, SCENARIOS, build_workflow


def main() -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser()
    parser.add_argument("--case", default=CASE_IDS[0], choices=CASE_IDS)
    parser.add_argument("--scenario", default="dry", choices=SCENARIOS)
    parser.add_argument("--engine", default="rule", choices=["rule", "llm", "llm_no_tools"])
    parser.add_argument("--pump-fault", action="store_true")
    args = parser.parse_args()

    workflow = build_workflow(args.case, args.scenario, pump_fault=args.pump_fault)
    assistant = Assistant(workflow, args.case, "terminal", engine=args.engine, user_id="operator")
    print(f"画像 {args.case} · 场景 {args.scenario} · 通道 {args.engine}（模拟环境，空行退出）")
    while True:
        try:
            text = input("你> ").strip()
        except (EOFError, KeyboardInterrupt):
            break
        if not text:
            break
        result = assistant.handle(text)
        tools = " → ".join(f"{t['tool']}:{t['code']}" for t in result["trace"]) or "无工具调用"
        print(f"Agent> {result['reply']}")
        print(f"       [会话状态 {result['session_state']} · 通道 {result['engine']} · {tools}]")
    mode = workflow.store.statuses[args.case].controller_mode.value
    print(f"结束。控制器模式：{mode}；灌溉记录 {len(workflow.store.irrigation_records[args.case])} 条（模拟）。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
