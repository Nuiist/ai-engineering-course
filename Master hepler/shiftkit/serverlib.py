"""Общие помощники MCP-серверов проекта 

Серверы запускаются отдельными процессами, поэтому пути и переключатели берутся из окружения
или из файлов: хост передаёт SHIFT_DATA_DIR / SHIFT_OUTBOX_DIR
"""
from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = Path(os.environ.get("SHIFT_DATA_DIR") or ROOT / "data")
OUTBOX_DIR = Path(os.environ.get("SHIFT_OUTBOX_DIR") or ROOT / "outbox")
AUDIT_LOG_PATH = OUTBOX_DIR / "audit_log.jsonl"

def read_json(path: Path):
    return json.loads(path.read_text(encoding="utf-8-sig"))


def log_action(server: str, action: str, params: dict, result: dict) -> None:       #   Журналирует каждый вызов инструмента 
    entry = {"timestamp": datetime.now(timezone.utc).isoformat(), "server": server, "action": action,
             "params": params, "ok": bool(result.get("ok"))}
    AUDIT_LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
    with AUDIT_LOG_PATH.open("a", encoding="utf-8") as f:
        f.write(json.dumps(entry, ensure_ascii=False) + "\n")
