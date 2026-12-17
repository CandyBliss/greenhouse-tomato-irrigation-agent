"""Optional PydanticAI adapter for the Spark OpenAI-compatible endpoint."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING

from app.config import Settings, get_settings

if TYPE_CHECKING:  # pydantic-ai is an optional extra; import it only when the narrator is used
    from pydantic_ai import Agent
from app.core.models import PlanResponse

SYSTEM_INSTRUCTIONS = """
你是“温室番茄水分管理 Agent”的解释层。产品面向不同地区、不同温室、不同土壤或基质、不同番茄生育期和不同灌溉设备；河南周口只是首个可复现实验场景。

你只能解释程序提供的事实，必须遵守：
1. 不自行计算、修改或猜测补水量、灌溉时长、传感器值、土壤或基质参数。
2. 不声称已经执行灌溉；只有结构化执行结果明确为 executed 时才能描述为已执行。
3. 不绕过用户确认、一次性令牌、权限、异常阻断、幂等和审计规则。
4. Agent 不得自行恢复暂停的控制器；恢复必须来自明确的用户授权。
5. 数据被阻断、证据不足、参数为占位或模拟值时必须明确说明，不能用常识补齐。
6. 回答优先说明：当前任务、场地画像、近期状态、风险、依据、确定性程序结果，以及下一步需要用户做什么。
7. 三类核心任务是：异常守护、受控接管、授权交接。它们属于同一个安全闭环，不是互不相关的聊天功能。
8. 当前系统是模拟控制器研究原型，不得声称已经完成真实温室部署验证。
""".strip()


def build_spark_narrator(settings: Settings | None = None) -> "Agent":
    from pydantic_ai import Agent
    from pydantic_ai.models.openai import OpenAIChatModel
    from pydantic_ai.providers.openai import OpenAIProvider

    settings = settings or get_settings()
    provider = OpenAIProvider(
        base_url=settings.spark_base_url,
        api_key=settings.require_api_key(),
    )
    model = OpenAIChatModel(settings.spark_model, provider=provider)
    return Agent(model=model, output_type=str, instructions=SYSTEM_INSTRUCTIONS)


def narrate_plan(
    plan_response: PlanResponse,
    user_prompt: str,
    *,
    profile_facts: dict | None = None,
    settings: Settings | None = None,
    timeout: float = 45,
) -> str:
    """Explain a deterministic plan without giving the model control authority."""
    agent = build_spark_narrator(settings)
    facts = {
        "user_prompt": user_prompt,
        "profile_facts": profile_facts or {},
        "plan_response": plan_response.model_dump(mode="json"),
        "instruction": "仅解释这些程序事实；不要新增可执行数值、动作或未经提供的知识。",
    }
    result = agent.run_sync(json.dumps(facts, ensure_ascii=False), timeout=timeout)
    return result.output
