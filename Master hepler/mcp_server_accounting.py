"""
  ok=True                   — запись найдена
  ok=False, found=False     — такого кода нет в учёте
  ok=False (без found)      — сбой системы учёта: данные не получены
"""
from __future__ import annotations

import json

from mcp.server.mcpserver import MCPServer

from shiftkit.serverlib import ( DATA_DIR, log_action, read_json)
from shiftkit.textutil import norm_code

SERVER = "promtech-accounting"

app = MCPServer(
    name=SERVER,
    instructions=("MCP-сервер учёта: проверить код оборудования по реестру и прочитать оперативный "
                  "статус без прямого доступа к боевой системе."),
)


def _registry() -> list[dict]:
    return read_json(DATA_DIR / "equipment_registry.json")["equipment"]


def _find(items: list[dict], equipment_id: str) -> dict | None:
    return next((x for x in items if norm_code(x.get("id", "")) == norm_code(str(equipment_id))), None)


@app.resource("equipment://list")
def list_equipment() -> str:                                #  реестр оборудования для чтения хостом без вызова tool

    return json.dumps(_registry(), ensure_ascii=False, indent=2)


@app.tool()
def registry_lookup(equipment_id: str) -> dict:                     #Проверяет код оборудования по реестру НСИ: точное совпадение
    try:
        item = _find(_registry(), equipment_id)
        if item is None:
            result = {"ok": False, "found": False, "error": f"Оборудование {equipment_id} не найдено в реестре"}
        else:
            result = {"ok": True, "found": True, "equipment": item}
    except (OSError, ValueError, KeyError) as exc:
        result = {"ok": False, "error": f"Источник данных недоступен: {exc.__class__.__name__}"}
    log_action(SERVER, "registry_lookup", {"equipment_id": equipment_id}, result)
    return result


@app.tool()
def get_equipment_status(equipment_id: str) -> dict:                #Возвращает оперативный статус оборудования из системы учёта по его коду.
    try:
        
        item = _find(_registry(), equipment_id)
        if item is None:
            result = {"ok": False, "found": False, "error": f"Оборудование {equipment_id} не найдено в реестре"}
        else:
            db = read_json(DATA_DIR / "equipment_status.json")
            rec = _find(db.get("equipment", []), equipment_id)
            if rec is None:
                result = {"ok": False, "found": True, "error": f"Для {item['id']} нет записи о статусе в учёте"}
            else:
                result = {"ok": True, "found": True, "equipment_id": item["id"], "name": item["name"],
                          "status": rec.get("status"), "location": rec.get("location"),
                          "last_service": rec.get("last_service"), "note": rec.get("note", ""),
                          "updated_at": db.get("updated_at")}
   
    except (OSError, ValueError, KeyError) as exc:
        result = {"ok": False, "error": f"Источник данных недоступен: {exc.__class__.__name__}"}
    log_action(SERVER, "get_equipment_status", {"equipment_id": equipment_id}, result)
    return result


if __name__ == "__main__":
    app.run(transport="stdio")
