
from __future__ import annotations

import sys

from pathlib import Path

from .llm import make_backend
from .mcp_host import McpError, McpSession
from .rag import CorpusError, CorpusIndex




def cmd_check(args, agent) -> int:
    """Проверяет, что всё готово к запуску и к защите."""
    ok = True

    def line(good: bool, text: str) -> None:
        nonlocal ok
        ok = ok and good
        print(("[ OK ] " if good else "[FAIL] ") + text)

    for name in ("equipment_registry.json", "equipment_status.json"):
        line((agent.DATA / name).exists(), f"данные: data/{name}")
    try:
        idx = CorpusIndex.build(agent.CORPUS, agent.ROOT)
        line(True, f"корпус: {idx.files} файлов, {len(idx.chunks)} фрагментов, отпечаток {idx.fingerprint}")
    except CorpusError as exc:
        line(False, f"корпус: {exc}")
    try:
        from importlib.metadata import version
        line(True, f"SDK mcp {version('mcp')}")
    except Exception:
        line(False, "пакет mcp не установлен (pip install mcp, как в модуле 6)")
    for kind, extra in (("accounting", {}), ("requests", {"SHIFT_CONFIRM_SECRET": "check"})):
        try:
            env = {"SHIFT_DATA_DIR": str(agent.DATA), "SHIFT_OUTBOX_DIR": str(agent.OUTBOX), **extra}
            with McpSession(kind, agent.SERVER_SCRIPTS[kind], env) as session:
                cat = session.catalog()
                line(True, f"MCP «{cat['server']}»: tools — {', '.join(x['name'] for x in cat['tools'])}; "
                           f"resources — {', '.join(r['uri'] for r in cat['resources']) or '—'}")
        except McpError as exc:
            line(False, f"MCP «{kind}»: {exc}")
    gitignore = agent.ROOT / ".gitignore"
    line(gitignore.exists() and ".env" in gitignore.read_text(encoding="utf-8").splitlines(), ".env указан в .gitignore (ключ не попадёт в git)")
    name = "ollama" if args.offline else args.backend
    try:
        backend = make_backend(name)
        line(True, f"модель: {backend.label}")
        if args.ping:
            with backend:
                reply = backend.chat([{"role": "system", "content": "Отвечай коротко."}, {"role": "user", "content": "Ответь одним словом: ок"}], [])
            line(bool(reply.text), f"ответ модели: {reply.text.strip()[:40]!r}, токенов {reply.usage['total']}")
    except Exception as exc:
        line(False, f"модель: {type(exc).__name__}: {exc}")
    return 0 if ok else 1


