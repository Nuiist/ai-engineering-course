"""
Внутренний формат сообщений (одинаковый для всех адаптеров):
  {"role": "system"|"user", "content": str}
  {"role": "assistant", "content": str, "tool_calls": [{"id", "name", "arguments": dict}]}
  {"role": "tool", "tool_call_id": str, "name": str, "content": str(JSON)}
"""
from __future__ import annotations

import copy
import json
import os
import time
from dataclasses import dataclass, field


class BackendError(Exception):
    pass


@dataclass
class ToolCall:
    name: str
    arguments: dict
    id: str = ""
    bad_args: str | None = None     # сырые аргументы, если модель прислала невалидный JSON


@dataclass
class Reply:
    text: str = ""
    calls: list[ToolCall] = field(default_factory=list)
    usage: dict = field(default_factory=lambda: {"prompt": 0, "completion": 0, "total": 0})
    ms: int = 0


def _usage(u) -> dict:
    p = getattr(u, "prompt_tokens", 0) or 0
    c = getattr(u, "completion_tokens", 0) or 0
    return {"prompt": p, "completion": c, "total": getattr(u, "total_tokens", 0) or (p + c) }


def _parse_args(raw) -> tuple[dict, str | None]:
    if isinstance(raw, dict):
        return raw, None
    try:
        val = json.loads(raw or "{}")
        return (val, None) if isinstance(val, dict) else ({}, str(raw))
    except (TypeError, ValueError):
        return {}, str(raw)


def clean_schema(obj):                                              #приводит JSON-схему к виду, который понимает GigaChat. Не работает иначе
    obj = copy.deepcopy(obj)

    def walk(o):
        if isinstance(o, dict):
            if "anyOf" in o:
                for item in o["anyOf"]:
                    if item.get("type") != "null":
                        o.update(item)
                        break
                del o["anyOf"]
            if "type" in o and isinstance(o["type"], list):
                types = [t for t in o["type"] if t != "null"]
                o["type"] = types[0] if types else "string"
            for k in ("title", "default", "additionalProperties"):
                o.pop(k, None)
            return {k: walk(v) for k, v in o.items()}
        if isinstance(o, list):
            return [walk(i) for i in o]
        return o

    return walk(obj)


class GigaChatBackend:
    single_call = True  # GigaChat возвращает один вызов функции за ход

    def __init__(self) -> None:
        self.creds = os.getenv("GIGACHAT_CREDENTIALS")
        if not self.creds:
            raise BackendError("Нет GIGACHAT_CREDENTIALS в .env. Для локальной модели запустите с --offline.")
        self.model = os.getenv("GIGACHAT_MODEL", "GigaChat-2-Pro")
        self.label = f"gigachat:{self.model}"
        self.client = None

    def __enter__(self):
        from gigachat import GigaChat  # импорт здесь: библиотека нужна только для этого режима
        self._cm = GigaChat(credentials=self.creds, scope=os.getenv("GIGACHAT_SCOPE", "GIGACHAT_API_PERS"), verify_ssl_certs=False)
        self.client = self._cm.__enter__()
        return self

    def __exit__(self, *exc):
        return self._cm.__exit__(*exc)

    @staticmethod
    def _messages(messages: list[dict]) -> list[dict]:
        out = []
        for m in messages:
            if m["role"] == "assistant" and m.get("tool_calls"):
                c = m["tool_calls"][0]
                out.append({"role": "assistant", "content": m.get("content") or "",
                            "function_call": {"name": c["name"], "arguments": c["arguments"]}})
            elif m["role"] == "tool":
                out.append({"role": "function", "name": m["name"], "content": m["content"]})
            else:
                out.append({"role": m["role"], "content": m["content"]})
        return out

    def chat(self, messages: list[dict], tools: list[dict]) -> Reply:
        t0 = time.time()
        payload = {"model": self.model, "messages": self._messages(messages), "temperature": 0.1, "max_tokens": 4096}
        functions = [clean_schema({"name": t["function"]["name"], "description": t["function"].get("description", ""),
                                   "parameters": t["function"].get("parameters", {})}) for t in tools]
        if functions:
            payload["functions"] = functions
            payload["function_call"] = "auto"
        response = self.client.chat(payload)
        msg = response.choices[0].message
        fc = getattr(msg, "function_call", None)
        tc = getattr(msg, "tool_calls", None)
        calls = []
        if fc:
            args, bad = _parse_args(fc.arguments)
            calls.append(ToolCall(fc.name, args, bad_args=bad))
        elif tc:
            args, bad = _parse_args(tc[0].function.arguments)
            calls.append(ToolCall(tc[0].function.name, args, bad_args=bad))
        return Reply(text=msg.content or "", calls=calls, usage=_usage(getattr(response, "usage", None)),
                     ms=int((time.time() - t0) * 1000))


class OllamaBackend:                                            # добавил ибо гигачат плохо работает + чтобы токены не тратились на тестах 
    single_call = False

    def __init__(self) -> None:
        self.model = os.getenv("OLLAMA_MODEL", "qwen3.5:4b")
        self.url = os.getenv("OLLAMA_URL", "http://127.0.0.1:11434/v1")
        self.label = f"ollama:{self.model}"
        self.client = None

    def __enter__(self):
        from openai import OpenAI
        self.client = OpenAI(api_key="ollama", base_url=self.url)
        return self

    def __exit__(self, *exc):
        return False

    def chat(self, messages: list[dict], tools: list[dict]) -> Reply:
        t0 = time.time()
        oa = []
        for m in messages:
            if m["role"] == "assistant" and m.get("tool_calls"):
                oa.append({"role": "assistant", "content": m.get("content") or "", "tool_calls": [
                    {"id": c["id"], "type": "function", "function": {"name": c["name"], "arguments": json.dumps(c["arguments"], ensure_ascii=False)}}
                    for c in m["tool_calls"]]})
            elif m["role"] == "tool":
                oa.append({"role": "tool", "tool_call_id": m["tool_call_id"], "content": m["content"]})
            else:
                oa.append({"role": m["role"], "content": m["content"]})
        resp = self.client.chat.completions.create(model=self.model, messages=oa, tools=tools, tool_choice="auto", temperature=0.1)
        msg = resp.choices[0].message
        calls = []
        for tc in (msg.tool_calls or []):
            args, bad = _parse_args(tc.function.arguments)
            calls.append(ToolCall(tc.function.name, args, bad_args=bad))
        return Reply(text=msg.content or "", calls=calls, usage=_usage(getattr(resp, "usage", None)), ms=int((time.time() - t0) * 1000))


def make_backend(name: str):
    if name == "auto":
        name = "gigachat" if os.getenv("GIGACHAT_CREDENTIALS") else "ollama"
    if name == "gigachat":
        return GigaChatBackend()
    if name == "ollama":
        return OllamaBackend()
    raise BackendError(f"Неизвестный режим модели: {name}")
