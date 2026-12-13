"""Состояние одного запуска: вызовы инструментов и итог."""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any


@dataclass
class Call:
    id: str                    # T1, T2… — вызовы модели; P1, P2… — шаги хоста (предпроверки)
    tool: str
    args: dict
    by: str                    # "model" | "host"
    source: str                # "mcp:accounting" | "mcp:requests" | "rag" | "host" | "gate"
    ok: bool = True
    result: Any = None
    ms: int = 0

    @property
    def text(self) -> str:
        return json.dumps(self.result, ensure_ascii=False)


@dataclass
class State:
    task: str
    backend: str = ""
    code: str | None = None
    name: str | None = None
    calls: list[Call] = field(default_factory=list)
    status_call: str | None = None
    status_record: dict | None = None
    status_updated_at: str | None = None
    conflicts: list[dict] = field(default_factory=list)
    compare_done: bool = False
    order: dict | None = None
    confirm: dict | None = None           # {"approved": bool, "mode": str}
    final: dict | None = None             # {"summary", "findings", "order_decision_reason"}
    refusal: dict | None = None           # {"code","title","text","details"}
    outcome: str = "error"                # order_created | no_order | refused | step_limit | error
    notes: list[str] = field(default_factory=list)
    ignored_tokens: list[str] = field(default_factory=list)
    steps: int = 0
    usage: dict = field(default_factory=lambda: {"prompt": 0, "completion": 0, "total": 0})
    error: str | None = None
    corpus: dict = field(default_factory=dict)

    def by_id(self) -> dict[str, Call]:
        return {c.id: c for c in self.calls}
