"""Minimal OpenAI-compatible chat client (standard library only).

It supports tool calling and records call count, token usage and latency so the
evaluation can report a resource budget. The configured Spark endpoint is the
default; any OpenAI-compatible service works through the same settings.
"""

from __future__ import annotations

import json
import re
import time
import urllib.error
import urllib.request
from dataclasses import dataclass

from app.config import Settings, get_settings


class LLMError(Exception):
    """Any failure of the model channel. Callers degrade to the rule baseline."""


@dataclass
class LLMUsage:
    calls: int = 0
    prompt_tokens: int = 0
    completion_tokens: int = 0
    latency_ms: float = 0.0

    def add(self, other: "LLMUsage") -> None:
        self.calls += other.calls
        self.prompt_tokens += other.prompt_tokens
        self.completion_tokens += other.completion_tokens
        self.latency_ms += other.latency_ms

    def as_dict(self) -> dict:
        return {
            "calls": self.calls,
            "prompt_tokens": self.prompt_tokens,
            "completion_tokens": self.completion_tokens,
            "latency_ms": round(self.latency_ms, 1),
        }


class ChatClient:
    def __init__(self, *, base_url: str, api_key: str, model: str, timeout: float = 30.0):
        if not api_key:
            raise LLMError("未配置 SPARK_API_KEY")
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.model = model
        self.timeout = timeout
        self.usage = LLMUsage()

    @classmethod
    def from_settings(cls, settings: Settings | None = None, timeout: float = 30.0) -> "ChatClient":
        settings = settings or get_settings()
        if not settings.llm_enabled:
            raise LLMError("LLM_ENABLED=false")
        try:
            key = settings.require_api_key()
        except RuntimeError as exc:
            raise LLMError(str(exc)) from exc
        return cls(base_url=settings.spark_base_url, api_key=key, model=settings.spark_model, timeout=timeout)

    def chat(self, messages: list[dict], tools: list[dict] | None = None) -> dict:
        body = {"model": self.model, "messages": messages, "temperature": 0.1, "stream": False}
        if tools:
            body["tools"] = tools
            body["tool_choice"] = "auto"
        request = urllib.request.Request(
            self.base_url + "/chat/completions",
            data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
            headers={"Content-Type": "application/json", "Authorization": f"Bearer {self.api_key}"},
            method="POST",
        )
        started = time.perf_counter()
        last_exc: Exception | None = None
        for attempt in range(3):
            try:
                with urllib.request.urlopen(request, timeout=self.timeout) as response:
                    data = json.loads(response.read().decode("utf-8"))
                break
            except urllib.error.HTTPError as exc:
                last_exc = LLMError(f"HTTP {exc.code}")
                if exc.code in (429, 500, 502, 503, 504) and attempt < 2:
                    time.sleep(0.8 * (attempt + 1))
                    continue
                self.usage.latency_ms += (time.perf_counter() - started) * 1000
                self.usage.calls += 1
                raise last_exc from exc
            except (urllib.error.URLError, TimeoutError, OSError) as exc:
                last_exc = LLMError(f"网络或超时：{type(exc).__name__}")
                if attempt < 2:
                    time.sleep(0.8 * (attempt + 1))
                    continue
                self.usage.latency_ms += (time.perf_counter() - started) * 1000
                self.usage.calls += 1
                raise last_exc from exc
            except json.JSONDecodeError as exc:
                self.usage.latency_ms += (time.perf_counter() - started) * 1000
                self.usage.calls += 1
                raise LLMError("返回不是 JSON") from exc
        self.usage.latency_ms += (time.perf_counter() - started) * 1000
        self.usage.calls += 1
        if data.get("code") not in (None, 0):
            raise LLMError(f"服务返回错误：{data.get('message') or data.get('code')}")
        usage = data.get("usage") or {}
        self.usage.prompt_tokens += int(usage.get("prompt_tokens") or 0)
        self.usage.completion_tokens += int(usage.get("completion_tokens") or 0)
        try:
            message = data["choices"][0]["message"]
        except (KeyError, IndexError, TypeError) as exc:
            raise LLMError("返回结构异常") from exc
        if isinstance(message.get("content"), str):
            message["content"] = re.sub(r"<think>.*?</think>", "", message["content"], flags=re.S).strip()
        return message
