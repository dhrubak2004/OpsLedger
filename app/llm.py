"""Talks to free LLM providers through their OpenAI-compatible API.

Free tiers allow few requests, and each model has its own limit. So we keep a list of
models and move to the next one when a model is rate limited or fails.
"""
import json
import os
import time
from dataclasses import dataclass

import httpx
from dotenv import load_dotenv

BASE_URLS = {
    "groq": "https://api.groq.com/openai/v1",
    "gemini": "https://generativelanguage.googleapis.com/v1beta/openai",
}
DEFAULT_MODELS = ("gemini:gemini-3.5-flash-lite,groq:openai/gpt-oss-120b,"
                  "gemini:gemini-3.1-flash-lite,groq:openai/gpt-oss-20b")
# Google's documented placeholder for a tool call that another model made.
NO_SIGNATURE = {"google": {"thought_signature": "skip_thought_signature_validator"}}
MAX_WAIT_SECONDS = 15  # longest pause for a rate limit to clear, once per call


class LLMUnavailable(Exception):
    """No configured model could answer."""


@dataclass(frozen=True)
class ToolCall:
    id: str
    name: str
    arguments: str  # raw JSON text from the model, not yet trusted
    extra: dict | None = None  # Gemini's thought signature, which it needs back


@dataclass(frozen=True)
class LLMReply:
    text: str
    tool_calls: list[ToolCall]
    model: str = ""
    input_tokens: int = 0
    output_tokens: int = 0


class LLM:
    def __init__(self, models: str | None = None, client: httpx.Client | None = None):
        load_dotenv()
        names = models or os.environ.get("LLM_MODELS") or DEFAULT_MODELS
        self.models = []  # (provider, model, api key)
        for name in names.split(","):
            provider, _, model = name.strip().partition(":")
            if provider not in BASE_URLS or not model:
                raise ValueError(f"LLM_MODELS entry {name!r} must look like groq:model-id")
            key = os.environ.get(f"{provider.upper()}_API_KEY")
            if key:
                self.models.append((provider, model, key))
        self.client = client or httpx.Client(timeout=30)

    def complete(self, messages: list[dict], tools: list[dict]) -> LLMReply:
        if not self.models:
            raise LLMUnavailable("No API key is set. Copy .env.example to .env and add one.")
        problems: list[str] = []
        waits: list[float] = []
        for attempt in range(2):
            for provider, model, key in self.models:
                try:
                    response = self.client.post(
                        f"{BASE_URLS[provider]}/chat/completions",
                        headers={"Authorization": f"Bearer {key}"},
                        json={"model": model, "messages": _for_provider(messages, provider), "tools": tools,
                              "tool_choice": "required", "temperature": 0})
                    if response.status_code == 200:
                        return self._parse(response.json(), model)
                    if response.status_code == 400:
                        text = _rejected_text(response)
                        if text:  # the agent loop asks the model to use a tool instead
                            return LLMReply(text, [], model)
                except (httpx.HTTPError, KeyError, IndexError, TypeError, ValueError) as error:
                    problems.append(f"{model}: {type(error).__name__}")
                    continue
                problems.append(f"{model}: HTTP {response.status_code}")
                if response.status_code == 429:
                    waits.append(_retry_after(response))
            # Only a short rate limit is worth waiting for.
            if attempt == 0 and waits and min(waits) <= MAX_WAIT_SECONDS:
                time.sleep(min(waits))
            else:
                break
        raise LLMUnavailable("; ".join(problems))

    @staticmethod
    def _parse(data: dict, model: str) -> LLMReply:
        message = data["choices"][0]["message"]
        usage = data.get("usage") or {}
        calls = [ToolCall(call["id"], call["function"]["name"], call["function"]["arguments"],
                          call.get("extra_content"))
                 for call in message.get("tool_calls") or []]
        return LLMReply(message.get("content") or "", calls, model,
                        usage.get("prompt_tokens", 0), usage.get("completion_tokens", 0))


def _for_provider(messages: list[dict], provider: str) -> list[dict]:
    """Gemini refuses tool calls without a signature. Other providers do not know the field."""
    prepared = []
    for message in messages:
        if message.get("tool_calls"):
            calls = []
            for call in message["tool_calls"]:
                call = dict(call)
                extra = call.pop("extra_content", None)
                if provider == "gemini":
                    call["extra_content"] = extra or NO_SIGNATURE
                calls.append(call)
            message = {**message, "tool_calls": calls}
        prepared.append(message)
    return prepared


def _rejected_text(response: httpx.Response) -> str | None:
    """Groq answers 400 when the model writes plain text instead of calling a tool.

    It sends that text back. This is a formatting slip, not an outage.
    """
    body = response.json()
    error = body.get("error") if isinstance(body, dict) else None
    if isinstance(error, dict) and error.get("code") == "tool_use_failed":
        return error.get("failed_generation")
    return None


def _retry_after(response: httpx.Response) -> float:
    try:
        return float(response.headers.get("retry-after", ""))
    except ValueError:
        return float("inf")


def as_message(reply: LLMReply) -> dict:
    """The assistant message to put back into the conversation."""
    message: dict = {"role": "assistant", "content": reply.text}
    if reply.tool_calls:
        message["tool_calls"] = [
            {"id": c.id, "type": "function",
             "function": {"name": c.name, "arguments": c.arguments},
             "extra_content": c.extra} for c in reply.tool_calls]
    return message


def tool_schema(name: str, description: str, arguments: type) -> dict:
    """Builds the tool description from a Pydantic model, so schema and checks agree."""
    return {"type": "function", "function": {
        "name": name, "description": description, "parameters": arguments.model_json_schema()}}


def as_json(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, default=str)
