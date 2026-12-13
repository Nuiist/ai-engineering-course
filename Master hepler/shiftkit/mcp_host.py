"""Хост-сторона MCP """
from __future__ import annotations

import asyncio
import concurrent.futures
import json
import os
import sys
import threading
from pathlib import Path
from typing import Any


class McpError(Exception):
    """Сбой транспорта MCP: сервер не поднялся, завис или завершился."""


class McpSession:
    def __init__(self, name: str, script: Path, env: dict[str, str] | None = None, timeout: float = 20.0) -> None:
        self.name, self.script, self.env, self.timeout = name, Path(script), env or {}, timeout
        self.server_name: str = name   # уточняется из ответа сервера на initialize
        self.tools: list = []
        self.resources: list = []
        self._ready = threading.Event()
        self._error: BaseException | None = None
        self._thread: threading.Thread | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._queue: asyncio.Queue | None = None

    # ---- жизненный цикл
    def __enter__(self) -> "McpSession":
        self.start()
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    def start(self) -> None:
        self._thread = threading.Thread(target=self._run, name=f"mcp-{self.name}", daemon=True)
        self._thread.start()
        if not self._ready.wait(self.timeout + 10):
            raise McpError(f"{self.name}: сервер не ответил за {self.timeout:.0f} с")
        if self._error is not None:
            raise McpError(f"{self.name}: не удалось запустить MCP-сервер ({self.script.name}): {self._error!r}")

    def _run(self) -> None:
        try:
            asyncio.run(self._main())
        except BaseException as exc:  # сервер упал или SDK не установлен
            if self._error is None:
                self._error = exc
        finally:
            self._ready.set()

    async def _main(self) -> None:
        from mcp import ClientSession
        from mcp.client.stdio import StdioServerParameters, stdio_client

        self._loop = asyncio.get_running_loop()
        self._queue = asyncio.Queue()
        # SDK передаёт серверу только безопасное подмножество окружения, поэтому нужное - явно.
        env = {"PYTHONUTF8": "1", **{k: v for k, v in os.environ.items() if k.startswith("SHIFT_")}, **self.env}
        params = StdioServerParameters(command=sys.executable, args=[str(self.script)], env=env)
        async with stdio_client(params) as (read, write):
            async with ClientSession(read, write) as session:
                init = await session.initialize()
                info = getattr(init, "server_info", None) or getattr(init, "serverInfo", None)
                self.server_name = getattr(info, "name", None) or self.name
                self.tools = list((await session.list_tools()).tools)
                try:
                    self.resources = list((await session.list_resources()).resources)
                except Exception:
                    self.resources = []
                self._ready.set()
                while True:
                    item = await self._queue.get()
                    if item is None:
                        break
                    name, args, fut = item
                    try:
                        fut.set_result(await asyncio.wait_for(session.call_tool(name, args), self.timeout))
                    except Exception as exc:
                        fut.set_exception(exc)

    # ---- вызовы
    def call_tool(self, name: str, args: dict) -> dict:                                             #Вызывает tool по  MCP и возвращает разобранный JSON-ответ сервера    
         #Ошибки ПРЕДМЕТНОЙ области приходят внутри ответа ({"ok": False, ...}). McpError - сбой транспорта.
        
        if self._error is not None or self._loop is None or not self._thread or not self._thread.is_alive():
            raise McpError(f"{self.name}: сессия MCP не активна ({self._error!r})")
        fut: concurrent.futures.Future = concurrent.futures.Future()
        self._loop.call_soon_threadsafe(self._queue.put_nowait, (name, args, fut))
        try:
            res = fut.result(timeout=self.timeout + 5)
        except Exception as exc:
            raise McpError(f"{self.name}: вызов {name} не выполнен: {exc!r}") from exc
        text = "".join(getattr(c, "text", "") or "" for c in (res.content or []))
        try:
            data: Any = json.loads(text) if text else {}
        except ValueError:
            data = {"ok": False, "error": text or "пустой ответ сервера"}
        if not isinstance(data, dict):
            data = {"ok": False, "error": f"неожиданный ответ сервера: {text[:120]}"}
        if getattr(res, "is_error", None) or getattr(res, "isError", None):
            data.setdefault("ok", False)
            data.setdefault("error", text[:200])
        return data

    def close(self) -> None:
        if self._loop is not None and self._queue is not None and self._thread and self._thread.is_alive():
            self._loop.call_soon_threadsafe(self._queue.put_nowait, None)
        if self._thread:
            self._thread.join(timeout=10)

    # ---- каталог (для трассы и вывода в консоль)
    def catalog(self) -> dict:
        return {"server": self.server_name,
                "tools": [{"name": t.name, "description": ((t.description or "").strip().splitlines() or [t.name])[0],
                           "schema": _schema_of(t)} for t in self.tools],
                "resources": [{"uri": str(r.uri), "name": getattr(r, "name", "")} for r in self.resources]}


def _schema_of(tool) -> dict:
    return getattr(tool, "input_schema", None) or getattr(tool, "inputSchema", None) or {"type": "object", "properties": {}}


def mcp_tools_to_functions(mcp_tools, hide: set[str] | frozenset[str] = frozenset()) -> list[dict]:             #    MCP list_tools  описание функций для модели 
    # Схема аргументов уже есть у MCP-сервера, хост руками её не описывает
    functions = []
    for t in mcp_tools:
        schema = _schema_of(t)
        props: dict[str, dict] = {}
        for pname, prop in (schema.get("properties") or {}).items():
            if pname in hide:
                continue
            ptype = prop.get("type")
            desc = prop.get("description") or prop.get("title") or pname
            if ptype == "array":
                ptype, desc = "string", f"{desc} (значения через запятую)"
            elif ptype not in ("string", "integer", "number", "boolean"):
                ptype = "string"
            props[pname] = {"type": ptype, "description": desc, **({"enum": prop["enum"]} if prop.get("enum") else {})}
        first = ((t.description or "").strip().splitlines() or [t.name])[0]
        functions.append({"type": "function", "function": {
            "name": t.name, "description": first,
            "parameters": {"type": "object", "properties": props,
                           "required": [r for r in (schema.get("required") or []) if r not in hide]}}})
    return functions
