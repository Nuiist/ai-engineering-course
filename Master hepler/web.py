"""
 http://127.0.0.1:8000

"""
from __future__ import annotations

import argparse
import json
import os
import threading
import time
import urllib.request
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import agent

HERE = Path(__file__).resolve().parent
RUN_LOCK = threading.Lock()   # один запуск за раз
RUNS: dict[str, "Run"] = {}
CONFIRM_TIMEOUT = 300         # секунд; нет ответа человека = отказ


class Run:
    def __init__(self, run_id: str) -> None:
        self.id = run_id
        self.events: list[dict] = []
        self.cv = threading.Condition()
        self.decision: bool | None = None
        self.waiting = False
        self.finished = False

    def emit(self, type_: str, **fields) -> None:
        with self.cv:
            self.events.append({"i": len(self.events) + 1, "t": agent.now_iso(), "type": type_, **fields})
            self.cv.notify_all()

    def confirm(self, draft: dict) -> tuple[bool, str]:
        with self.cv:
            self.decision, self.waiting = None, True
            self.cv.wait_for(lambda: self.decision is not None, timeout=CONFIRM_TIMEOUT)
            self.waiting = False
            return bool(self.decision), "web"

    def decide(self, approved: bool) -> bool:
        with self.cv:
            if not self.waiting:
                return False
            self.decision = bool(approved)
            self.cv.notify_all()
            return True

    def finish(self) -> None:
        with self.cv:
            self.finished = True
            self.cv.notify_all()


def slim(obj, limit: int = 4000) -> str:
    text = json.dumps(obj, ensure_ascii=False, indent=1)
    return text if len(text) <= limit else text[:limit] + f"\n… (ещё {len(text) - limit} симв.; полностью — в trace.json пакета)"


def to_ui(run: Run, ev: dict) -> None:
    """События трассы агента → события интерфейса."""
    t = ev["type"]
    if t == "run_start":
        run.emit("run_start", task=ev["task"], backend=ev["backend"])
    elif t == "llm":
        run.emit("llm", step=ev["step"], ms=ev["ms"], prompt_tokens=ev["prompt_tokens"], completion_tokens=ev["completion_tokens"],
                 total_tokens=ev["total_tokens"], wants=", ".join(ev["wants"]) or None)
    elif t == "tool":
        run.emit("tool", id=ev["id"], tool=ev["tool"], by=ev["by"], ok=ev["ok"], args=ev["arguments"], result_preview=slim(ev["result"]))
    elif t == "mcp_catalog":
        run.emit("mcp_catalog", server=ev["server"], resources=ev["resources"],
                 tools=[{"name": x["name"], "description": x["description"]} for x in ev["tools"]])
    elif t in ("guard", "refusal", "confirm_request", "confirm_response", "write_result"):
        run.emit(t, **{k: v for k, v in ev.items() if k not in ("sequence", "timestamp", "type")})
    elif t in ("step_limit", "error"):
        run.emit("note", text=ev.get("message") or f"Достигнут лимит шагов ({ev.get('max_steps')})")


def worker(run: Run, task: str, backend: str) -> None:
    t0 = time.time()
    try:
        st, trace, folder = agent.run_task(task, backend_name=backend, confirm=run.confirm, listeners=[lambda ev: to_ui(run, ev)],
                                           data_dir=agent.DATA)
        run.emit("done", result=agent.final_text(st), outcome=st.outcome, outcome_ru=agent.OUTCOME_RU.get(st.outcome, st.outcome),
                 refusal=(st.refusal or {}).get("code"), request_ids=[st.order["request_id"]] if st.order else [],
                 package=agent.rel(folder), files=sorted(p.name for p in folder.iterdir()) + ["ui_trace.json"],
                 tool_events=len(trace.tool_events), steps=st.steps, seconds=round(time.time() - t0, 1),
                 tokens=st.usage)
        agent.write_json(folder / "ui_trace.json", {"task": task, "backend": backend, "events": run.events})
    except Exception as exc:
        run.emit("error", message=f"Сбой интерфейса: {type(exc).__name__}: {exc}")
    finally:
        run.finish()
        RUN_LOCK.release()


def health() -> dict:
    ollama = False
    try:
        urllib.request.urlopen("http://127.0.0.1:11434/api/tags", timeout=0.6)
        ollama = True
    except Exception:
        pass
    corpus = len([p for p in agent.CORPUS.rglob("*") if p.is_file()]) if agent.CORPUS.exists() else 0   # плашка «Корпус» в интерфейсе
    return {"gigachat_key": bool(os.getenv("GIGACHAT_CREDENTIALS")), "ollama": ollama, "corpus_files": corpus, "busy": RUN_LOCK.locked()}


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args) -> None:
        pass

    def _send(self, code: int, body: bytes, ctype: str) -> None:
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _json(self, obj, code: int = 200) -> None:
        self._send(code, json.dumps(obj, ensure_ascii=False).encode("utf-8"), "application/json; charset=utf-8")

    def do_GET(self) -> None:
        path = self.path.split("?")[0]
        if path in ("/", "/index.html"):
            page = HERE / "ui.html"
            if not page.exists():
                return self._send(404, "ui.html не найден рядом с web.py".encode("utf-8"), "text/plain; charset=utf-8")
            return self._send(200, page.read_bytes(), "text/html; charset=utf-8")
        if path == "/api/health":
            return self._json(health())
        if path.startswith("/api/events/"):
            run = RUNS.get(path.rsplit("/", 1)[1])
            return self._stream(run) if run else self._json({"error": "нет такого запуска"}, 404)
        self._json({"error": "не найдено"}, 404)

    def _stream(self, run: Run) -> None:
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        sent = 0
        while True:
            with run.cv:
                run.cv.wait_for(lambda: len(run.events) > sent or run.finished, timeout=15)
                batch = run.events[sent:]
                sent += len(batch)
                done = run.finished and sent >= len(run.events)
            try:
                for ev in batch:
                    self.wfile.write(f"data: {json.dumps(ev, ensure_ascii=False)}\n\n".encode("utf-8"))
                if not batch:
                    self.wfile.write(b": ping\n\n")
                self.wfile.flush()
            except OSError:
                return
            if done:
                return

    def do_POST(self) -> None:
        length = int(self.headers.get("Content-Length") or 0)
        try:
            body = json.loads(self.rfile.read(length) or b"{}")
        except json.JSONDecodeError:
            return self._json({"error": "некорректный JSON"}, 400)
        path = self.path.split("?")[0]
        if path == "/api/run":
            task = str(body.get("task", "")).strip()[:2000]
            backend = body.get("backend") if body.get("backend") in ("gigachat", "ollama") else "auto"
            if not task:
                return self._json({"error": "Пустой запрос."}, 400)
            if not RUN_LOCK.acquire(blocking=False):
                return self._json({"error": "Уже идёт другой запуск. Дождитесь его завершения."}, 409)
            run = Run(uuid.uuid4().hex[:8])
            RUNS[run.id] = run
            for old in list(RUNS)[:-20]:
                RUNS.pop(old, None)
            threading.Thread(target=worker, args=(run, task, backend), daemon=True).start()
            return self._json({"run_id": run.id})
        if path.startswith("/api/confirm/"):
            run = RUNS.get(path.rsplit("/", 1)[1])
            return self._json({"ok": run.decide(bool(body.get("approved")))}) if run else self._json({"error": "нет такого запуска"}, 404)
        self._json({"error": "не найдено"}, 404)


def main() -> int:
    parser = argparse.ArgumentParser(description="ПромТех: веб-интерфейс агента")
    parser.add_argument("--port", type=int, default=8000)
    args = parser.parse_args()
    server = ThreadingHTTPServer(("127.0.0.1", args.port), Handler)
    print(f"Интерфейс: http://127.0.0.1:{args.port}   (остановка: Ctrl+C)")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
