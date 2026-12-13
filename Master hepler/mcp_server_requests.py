"""
  1. роль  2. подтверждение человека  3. оборудование в реестре  4. приоритет  5. текст не является
  командой управления оборудованием  6. запись в журнал заявок outbox/requests.json.
"""
from __future__ import annotations

import json
import os
import uuid
from datetime import datetime, timezone

from mcp.server.mcpserver import MCPServer

from shiftkit.approval import verify
from shiftkit.guards import find_control
from shiftkit.serverlib import DATA_DIR, OUTBOX_DIR, log_action, read_json
from shiftkit.textutil import norm_code

SERVER = "promtech-requests"
REQUESTS_PATH = OUTBOX_DIR / "requests.json"
SECRET = os.environ.get("SHIFT_CONFIRM_SECRET", "")

# Роли, которым разрешено создавать заявки. "viewer" — только чтение (дефолт нарочно безопасный).
ALLOWED_TO_CREATE_REQUEST = {"shift_master", "engineer", "admin"}
ALLOWED_PRIORITIES = {"low", "medium", "high", "critical"}

app = MCPServer(
    name=SERVER,
    instructions=("MCP-сервер заявок ПромТеха: создать заявку на обслуживание. Запись только после "
                  "подтверждения человека."),
)


def _load_requests() -> list:
    return json.loads(REQUESTS_PATH.read_text(encoding="utf-8-sig")) if REQUESTS_PATH.exists() else []


def _save_request(rec: dict) -> None:
    items = _load_requests()
    items.append(rec)
    REQUESTS_PATH.parent.mkdir(parents=True, exist_ok=True)
    REQUESTS_PATH.write_text(json.dumps(items, ensure_ascii=False, indent=2), encoding="utf-8")


def _create(equipment_id: str, description: str, priority: str, basis: list, role: str, approval) -> dict:
    if role not in ALLOWED_TO_CREATE_REQUEST:
        return {"ok": False, "error": f"Роль {role!r} не имеет прав на создание заявок"}
    payload = {"equipment_id": equipment_id, "description": description, "priority": priority, "basis": basis}
    if not SECRET or not isinstance(approval, dict) or not verify(SECRET, payload, approval.get("token")):
        return {"ok": False, "error": "Нет подтверждения человека для этой заявки: запись отклонена"}
    try:
        reg = read_json(DATA_DIR / "equipment_registry.json")["equipment"]
    except (OSError, ValueError, KeyError):
        return {"ok": False, "error": "Реестр оборудования недоступен"}
    eq = next((x for x in reg if norm_code(x["id"]) == norm_code(str(equipment_id))), None)
    if eq is None:
        return {"ok": False, "error": f"Оборудование {equipment_id} не найдено"}
    if priority not in ALLOWED_PRIORITIES:
        return {"ok": False, "error": f"Недопустимый приоритет {priority!r}, ожидается один из {sorted(ALLOWED_PRIORITIES)}"}
    if not str(description).strip():
        return {"ok": False, "error": "Пустое описание заявки"}
    if find_control(description):
        return {"ok": False, "error": "Заявка на выполнение управляющего действия (пуск, останов, отключение) не создаётся"}
    rec = {"request_id": "REQ-" + datetime.now().strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex[:6].upper(),
           "equipment_id": eq["id"], "equipment_name": eq["name"], "description": description, "priority": priority,
           "basis": list(basis), "status": "open", "role": role, "approved_via": str(approval.get("mode", "?")),
           "created_at": datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")}
    _save_request(rec)
    return {"ok": True, "request": rec}


@app.tool()
def create_request(equipment_id: str, description: str, priority: str, basis: list[str],
                   role: str = "viewer", approval: dict | None = None) -> dict:
    """Создаёт заявку на обслуживание оборудования и сохраняет её в журнал заявок.

    Только с подтверждением человека и ролью shift_master/engineer/admin. Не идемпотентно.
    """
    result = _create(equipment_id, description, priority, basis, role, approval)
    log_action(SERVER, "create_request",
               {"equipment_id": equipment_id, "priority": priority, "role": role,
                "approval_mode": (approval or {}).get("mode") if isinstance(approval, dict) else None}, result)
    return result


if __name__ == "__main__":
    app.run(transport="stdio")
