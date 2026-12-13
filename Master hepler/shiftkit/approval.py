"""Подтверждение записи: токен, который выдаёт ТОЛЬКО хост после ответа человека."""
from __future__ import annotations

import hashlib
import hmac
import json


def canonical(payload: dict) -> str:
    return json.dumps(
        {"equipment_id": str(payload["equipment_id"]), "description": str(payload["description"]),
         "priority": str(payload["priority"]), "basis": [str(x) for x in payload["basis"]]},
        ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def approval_token(secret: str, payload: dict) -> str:
    return hmac.new(secret.encode("utf-8"), canonical(payload).encode("utf-8"), hashlib.sha256).hexdigest()


def verify(secret: str, payload: dict, token) -> bool:
    return hmac.compare_digest(approval_token(secret, payload), str(token or ""))
