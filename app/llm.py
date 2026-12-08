"""LLM clients: Groq (OpenAI-compatible REST) and a scripted stub used only by automated tests."""
from __future__ import annotations

import json
import time
from dataclasses import dataclass, field

import httpx

from . import config


class LLMError(Exception):
    def __init__(self, kind: str, detail: str = ""):
        super().__init__(f"{kind}: {detail[:200]}")
        self.kind, self.detail = kind, detail


@dataclass
class LLMResult:
    content: str = ""
    tool_calls: list[dict] = field(default_factory=list)  # [{id, name, arguments(dict)}]
    tokens_in: int = 0
    tokens_out: int = 0
    latency_ms: int = 0
    model: str = ""


class GroqLLM:
    def __init__(self, api_key: str | None = None, base_url: str | None = None, client: httpx.Client | None = None):
        self.api_key = api_key if api_key is not None else config.GROQ_API_KEY
        self.base_url = (base_url or config.GROQ_BASE_URL).rstrip("/")
        self.client = client or httpx.Client(timeout=45)

    @property
    def configured(self) -> bool:
        return bool(self.api_key)

    def chat(self, messages: list[dict], tools: list[dict] | None = None, json_mode: bool = False,
             model: str | None = None, temperature: float = 0.2, max_tokens: int = 700) -> LLMResult:
        if not self.api_key:
            raise LLMError("no_api_key", "GROQ_API_KEY is not set")
        model = model or config.MAIN_MODEL
        body: dict = {"model": model, "messages": messages, "temperature": temperature, "max_tokens": max_tokens}
        if tools:
            body["tools"], body["tool_choice"] = tools, "auto"
        if json_mode:
            body["response_format"] = {"type": "json_object"}
        headers = {"Authorization": f"Bearer {self.api_key}", "Content-Type": "application/json"}
        t0 = time.perf_counter()
        last: Exception | None = None
        for attempt in range(4):
            try:
                resp = self.client.post(f"{self.base_url}/chat/completions", json=body, headers=headers)
            except httpx.HTTPError as e:
                last = LLMError("network", str(e))
                time.sleep(min(2 ** attempt, 6))
                continue
            if resp.status_code == 429 or resp.status_code >= 500:
                wait = min(float(resp.headers.get("retry-after", 2 ** (attempt + 1))), 20)
                last = LLMError("rate_limited" if resp.status_code == 429 else "server", resp.text)
                time.sleep(wait)
                continue
            if resp.status_code == 400:
                txt = resp.text
                raise LLMError("tool_use_failed" if "tool_use_failed" in txt else "bad_request", txt)
            if resp.status_code in (401, 403):
                raise LLMError("auth", "invalid or unauthorised API key")
            if resp.status_code != 200:
                raise LLMError("http_error", f"{resp.status_code} {resp.text}")
            return self._parse(resp.json(), model, int((time.perf_counter() - t0) * 1000))
        raise last or LLMError("unknown")

    @staticmethod
    def _parse(data: dict, model: str, ms: int) -> LLMResult:
        try:
            msg = data["choices"][0]["message"]
        except (KeyError, IndexError):
            raise LLMError("bad_response", json.dumps(data)[:200])
        calls = []
        for tc in msg.get("tool_calls") or []:
            raw = tc.get("function", {}).get("arguments") or "{}"
            try:
                args = json.loads(raw) if isinstance(raw, str) else dict(raw)
            except json.JSONDecodeError:
                args = {"_parse_error": True}
            calls.append({"id": tc.get("id") or f"call_{len(calls)}", "name": tc["function"]["name"], "arguments": args})
        usage = data.get("usage") or {}
        return LLMResult(content=(msg.get("content") or "").strip(), tool_calls=calls,
                         tokens_in=usage.get("prompt_tokens", 0), tokens_out=usage.get("completion_tokens", 0),
                         latency_ms=ms, model=data.get("model", model))


class ScriptedLLM:
    """Deterministic stand-in for tests ONLY. Each item is an LLMResult or a callable(messages, tools, json_mode)."""
    configured = True

    def __init__(self, script: list):
        self.script, self.calls = list(script), []

    def chat(self, messages, tools=None, json_mode=False, model=None, **_):
        self.calls.append({"messages": messages, "tools": tools, "json_mode": json_mode, "model": model})
        if not self.script:
            raise LLMError("script_exhausted")
        item = self.script.pop(0)
        res = item(messages, tools, json_mode) if callable(item) else item
        if isinstance(res, Exception):
            raise res
        res.model = res.model or (model or "scripted")
        return res


def call(name: str, **args) -> LLMResult:
    """Test helper: an LLM turn that requests one tool call."""
    return LLMResult(tool_calls=[{"id": f"c_{name}", "name": name, "arguments": args}], tokens_in=100, tokens_out=20)


def say(text: str) -> LLMResult:
    return LLMResult(content=text, tokens_in=100, tokens_out=30)
