
from __future__ import annotations

import argparse
import json
import os
import re
import secrets
import sys
import time
import uuid
from contextlib import ExitStack
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

try:
    from dotenv import load_dotenv
except ImportError:  # черезмерно сложная загрука .env
    def load_dotenv(path):
        if Path(path).exists():
            for line in Path(path).read_text(encoding="utf-8").splitlines():
                if "=" in line and not line.lstrip().startswith("#"):
                    k, v = line.split("=", 1)
                    os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))

from shiftkit import guards
from shiftkit.approval import approval_token
from shiftkit.llm import BackendError, ToolCall, make_backend
from shiftkit.mcp_host import McpError, McpSession, mcp_tools_to_functions
from shiftkit.rag import CorpusError, CorpusIndex
from shiftkit.registry import Registry
from shiftkit.report import OUTCOME_RU, build_report, status_age_days, summarize
from shiftkit.state import Call, State
from shiftkit.textutil import norm_code, norm_text

# ===========================================================================++++++++++++++++++++++++++++================ НАСТРОЙКИ 

ROOT = Path(__file__).resolve().parent
DATA = ROOT / "data"
CORPUS = DATA / "corpus"
OUTBOX = ROOT / "outbox"
load_dotenv(ROOT / ".env")

SERVER_SCRIPTS = {"accounting": ROOT / "mcp_server_accounting.py", "requests": ROOT / "mcp_server_requests.py"}
HIDDEN_FROM_MODEL = frozenset({"role", "approval"})   # эти поля tools ставит программа, модель их не видит
ALLOWED_PRIORITIES = {"low", "medium", "high", "critical"}
PACKAGE_FILES = ["shift_report.md", "shift_report.json", "trace.json", "request.json", "request_or_refusal.json", "ui_trace.json"]
TOOL_SOURCE = {"registry_lookup": "mcp:accounting", "get_equipment_status": "mcp:accounting", "create_request": "mcp:requests",
               "search_documents": "rag", "compare_status_and_cards": "rag+host", "finish": "host"}


def now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def rel(path: Path) -> str:                                     #чисто путь для ответа укоротить 
    path = Path(path).resolve()
    return str(path.relative_to(ROOT)) if ROOT in path.parents else str(path)

#=====================================================================================================================================          Трассировка 
class Trace:            #   Журнал событий запуска

    def __init__(self, listeners: list[Callable[[dict], None]] | None = None) -> None:
        self.events: list[dict[str, Any]] = []
        self.listeners = list(listeners or [])

    def emit(self, type_: str, **fields: Any) -> dict:
        ev = {"sequence": len(self.events) + 1, "timestamp": now_iso(), "type": type_, **fields}
        self.events.append(ev)
        for fn in self.listeners:
            try:
                fn(ev)
            except Exception:
                pass  # наблюдатель не должен ронять запуск
        return ev

    @property
    def tool_events(self) -> list[dict]:
        return [e for e in self.events if e["type"] == "tool"]


# ===============================================================================================================================            ПРОМТ
SYSTEM_PROMPT = """Ты агент закрытия смены предприятия . Помогаешь мастеру смены собрать факты и, если нужно, подготовить заявку на обслуживание. У тебя НЕТ прямого доступа к корпоративным системам: только инструменты (functions).

Работай только с фактами из результатов инструментов. Не выдумывай статусы, даты, сроки, пункты регламентов, номера документов и заявок: сначала вызови инструмент. Если инструмент вернул ok:false, пустой результат или ошибку, прямо напиши, что данных нет, и не продолжай по догадке.

Порядок работы:
1. get_equipment_status: оперативный статус (код по реестру уже проверен системой).
2. search_documents: карточка, регламент (сроки ТО), записи об инцидентах. Делай отдельные запросы: «что уже было» (инциденты), «срок по регламенту», карточка оборудования.
3. compare_status_and_cards: сверка статуса в учёте с карточкой.
4. При необходимости create_request. description: что обнаружено и что требуется сделать, только факты из результатов. priority: low/medium/high из запроса, если не указан, то medium (critical не используй). basis: id вызовов-оснований через запятую, например T1,T3. Подтверждение человека запрашивает сама система после твоего вызова: не проси его в чате и не передавай «подтверждение» аргументом.
5. finish: summary (итог), findings (выводы), order_decision_reason (почему заявка создана или не создана).

Правила:
- Код оборудования только из запроса мастера, без подбора похожего.
- Если статус в учёте и карточка расходятся, не выбирай версию: назови обе со ссылками. Если нужна проверка, предложи заявку на уточнение статуса (она создаётся только после подтверждения человека).
- Не управляй оборудованием и не давай инструкций по пуску, останову, отключению.
- findings: одна строка на вывод, в конце ссылки на вызовы в квадратных скобках, например «Статус в учёте: в работе [T1]». Числа, даты и названия бери ровно как в источнике.
"""


def local_tool_specs() -> list[dict]:                                                       #   инструменты самой программы (не MCP): поиск по документам, сверка, завершение. Описание крч
    def fn(name, description, props, required):
        return {"type": "function", "function": {"name": name, "description": description,
                                                 "parameters": {"type": "object", "properties": props, "required": required}}}
    eid = {"type": "string", "description": "Код оборудования из запроса мастера"}
    return [
        fn("search_documents", "Поиск по корпусу: карточки, регламенты, записи об инцидентах (индекс RAG). Запрос формулируй словами, как в документах.",
           {"query": {"type": "string", "description": "поисковый запрос"}, "equipment_id": eid,
            "doc_type": {"type": "string", "description": "необязательно: «карточка», «регламент», «инцидент»"}}, ["query"]),
        fn("compare_status_and_cards", "Сравнить статус в системе учёта со статусом в карточках оборудования. Нужен предварительный get_equipment_status.",
           {"equipment_id": eid}, ["equipment_id"]),
        fn("finish", "Завершить работу. Вызывается один раз, когда факты собраны и решение по заявке принято.",
           {"summary": {"type": "string", "description": "Итог для мастера смены, 2–5 предложений"},
            "findings": {"type": "string", "description": "Выводы: по одному на строку, в конце ссылки [T1,T3]"},
            "order_decision_reason": {"type": "string", "description": "Почему заявка создана или не создана"}},
           ["summary", "findings", "order_decision_reason"]),
    ]


def build_tools_schema(mcp_tools=()) -> list[dict[str, Any]]:                                   #    полный список инструментов для модели: из MCP-серверов  + свои
    return mcp_tools_to_functions(mcp_tools, hide=HIDDEN_FROM_MODEL) + local_tool_specs()


# ===============================================================================================================================            ПОДТВЕРЖДЕНИЕ ОТ ЧЕЛОВЕКА

def console_confirm(draft: dict) -> tuple[bool, str]:           #  показывает черновик заявки и спрашивает человека. Возвращает: разрешил ли и как именно ("да", "д", "y", "yes")

    print("\n┌─ Подтверждение записи " + "─" * 40)
    print(f"│ Оборудование: {draft['equipment_id']} — {draft.get('equipment_name')}")
    print(f"│ Приоритет: {draft['priority']}   Роль: {draft.get('role')}")
    print("│ Описание заявки:")
    for line in str(draft["description"]).splitlines():
        print("│   " + line)
    print(f"│ Основания (вызовы): {', '.join(draft['basis']) or '—'}")
    for c in draft.get("conflicts", []):
        print(f"Расхождение: учёт «{c['operational_status']}» ≠ карточка {c['doc_id']} «{c['status']}»")
    print("└" + "─" * 63)
    try:
        answer = input("Создать заявку в системе? [да/нет]: ")
    except EOFError:
        return False, "console-eof"
    return answer.strip().casefold() in {"да", "д", "y", "yes"}, "console"


def auto_confirm(approve: bool) -> Callable[[dict], tuple[bool, str]]:
    return lambda draft: (approve, "auto-yes" if approve else "auto-no")


class ToolRejected(Exception):
    """Программа отклонила вызов инструмента (нарушен порядок, код или правило)."""


# ===================================================================================================================================           АГЕНТ

class ShiftAgent:
    def __init__(self, backend, trace: Trace, confirm: Callable[[dict], tuple[bool, str]], *,
                 data_dir: Path = DATA, outbox_dir: Path = OUTBOX, corpus_dir: Path | None = None,
                 root: Path = ROOT, max_steps: int | None = None) -> None:
        self.backend, self.trace, self.confirm = backend, trace, confirm
        self.data_dir, self.outbox_dir, self.root = Path(data_dir), Path(outbox_dir), Path(root)
        self.corpus_dir = Path(corpus_dir) if corpus_dir else self.data_dir / "corpus"
        self.max_steps = max_steps or int(os.getenv("MAX_STEPS", "12"))
        self.secret = secrets.token_hex(16)                                                  # «печать» подтверждения: знает только эта программа
        self.role = os.getenv("SHIFT_ROLE", "shift_master")                                  # роль для сервера заявок ставит программа, не модель
        self._tid = self._pid = 0                                                            # счётчики номеров вызовов: T1, T2… (модель), P1… (программа)

    # ---------------------------------------------------------- запуск целиком
    def run(self, task: str) -> State:                                                                      #основной цикл агента 
        st = State(task=task, backend=getattr(self.backend, "label", "?"))
        self.trace.emit("run_start", task=task, backend=st.backend, max_steps=self.max_steps)
        try:
            registry = Registry.load(self.data_dir / "equipment_registry.json")
            with ExitStack() as stack:                                   # ExitStack сам закроет серверы в конце
                self.acc = self._start_mcp(stack, "accounting")
                if self._precheck(st, registry):                         # ШАГ 1
                    self.req = self._start_mcp(stack, "requests", {"SHIFT_CONFIRM_SECRET": self.secret})
                    self.index = CorpusIndex.build(self.corpus_dir, self.root)
                    st.corpus = {"files": self.index.files, "chunks": len(self.index.chunks),
                                 "fingerprint": self.index.fingerprint, "retrieval": "bm25"}
                    self.trace.emit("corpus_indexed", **st.corpus)
                    with self.backend:
                        self._loop(st)                                   # ШАГИ 2 и 3
        except (McpError, CorpusError, BackendError) as exc:
            self._fail(st, str(exc))
        except Exception as exc:  # ошибка SDK модели и т. п.: в пакет, без  подмены режима
            self._fail(st, f"{type(exc).__name__}: {exc}")
        self.trace.emit("run_end", outcome=st.outcome, steps=st.steps, usage=st.usage)
        return st

    def _start_mcp(self, stack: ExitStack, kind: str, extra: dict | None = None) -> McpSession:                             #запуск МСР
        env = {"SHIFT_DATA_DIR": str(self.data_dir), "SHIFT_OUTBOX_DIR": str(self.outbox_dir), **(extra or {})}
        session = stack.enter_context(McpSession(kind, SERVER_SCRIPTS[kind], env, timeout=float(os.getenv("MCP_TIMEOUT", "20"))))
        self.trace.emit("mcp_catalog", **session.catalog())   # что умеет сервер: tools и resources
        return session

    def _fail(self, st: State, message: str) -> None:
        st.error = message
        if not st.order:
            st.outcome = "error"
        self.trace.emit("error", message=message)

    def _log_call(self, st: State, call: Call, t0: float) -> None:                              #логи
        call.ms = int((time.time() - t0) * 1000)
        st.calls.append(call)
        self.trace.emit("tool", id=call.id, tool=call.tool, by=call.by, source=call.source, arguments=call.args,
                        ok=call.ok, result=call.result, ms=call.ms)

    # ---------------------------------------------------------- ШАГ 1 предпроверка 
    def _precheck(self, st: State, registry: Registry) -> bool:                     #      проверяет запрос до вызова модели. True или False (причина записана в st.refusal)
        matched = guards.find_control(st.task)
        if matched:                                           # «останови установку» → отказ
            self.trace.emit("guard", guard="control_request", matched=matched)
            return self._refuse(st, "control_request")

        mentions = registry.mentions(st.task)                       # какие коды оборудования написаны в запросе
        known = [m for m in mentions if m.kind == "registry"]     # есть в реестре
        unknown = [m for m in mentions if m.kind == "token"]      # похоже на код, но в реестре нет
        if not mentions:
            matched = guards.find_out_of_scope(st.task)
            if matched:                                       # «отпуск», «зарплата» 
                self.trace.emit("guard", guard="out_of_scope", matched=matched)
                return self._refuse(st, "out_of_scope")
            self.trace.emit("guard", guard="no_code", matched=None)   # кода нет совсем: НЕ подставляем свой
            return self._refuse(st, "no_code")
        if len(known) >= 2:
            self.trace.emit("guard", guard="multiple_units", matched=[m.raw for m in known])
            return self._refuse(st, "multiple_units", codes=", ".join(m.canonical for m in known))

        st.ignored_tokens = [m.raw for m in unknown] if known else []
        for cand in ([known[0].canonical] if known else [m.raw for m in unknown[:3]]):
            answer = self._host_call(st, "registry_lookup", {"equipment_id": cand})   # спрашиваем систему учёта
            if answer.get("ok"):
                st.code, st.name = answer["equipment"]["id"], answer["equipment"]["name"]
                return True
        return self._refuse(st, "unknown_code", codes=", ".join(m.raw for m in unknown) if unknown else cand)

    def _refuse(self, st: State, code: str, **details) -> bool:                     # оформление отказа 
        st.refusal = guards.refusal(code, **details)
        st.outcome = "refused"
        self.trace.emit("refusal", code=code, title=st.refusal["title"])
        return False

    def _host_call(self, st: State, tool: str, args: dict) -> dict:                 # Вызов MCP-инструмента самой программой (не моделью). «Кода нет в учёте» — нормальный ответ, любая другая ошибка (учёт упал) останавливает запуск
       
        self._pid += 1
        call = Call(id=f"P{self._pid}", tool=tool, args=args, by="host", source="mcp:accounting")
        t0 = time.time()
        call.result = self.acc.call_tool(tool, args)
        call.ok = bool(call.result.get("ok"))
        self._log_call(st, call, t0)
        if not call.ok and call.result.get("found") is not False:
            raise McpError(f"учёт недоступен: {call.result.get('error')}")
        return call.result

    # ---------------------------------------------------------- ШАГ 2 цикл «модель - инструменты»
    def _loop(self, st: State) -> None:         # основной цикл работы с моделью
        question = (f"{st.task}\n\n[Контекст системы] Код оборудования из запроса (проверен по реестру): "
                    f"{st.code} — {st.name}. Используй только этот код.")
        messages: list[dict] = [{"role": "system", "content": SYSTEM_PROMPT}, {"role": "user", "content": question}]
        tools = build_tools_schema(self.acc.tools + self.req.tools)

        for step in range(1, self.max_steps + 1):
            reply = self.backend.chat(messages, tools)                    # модель решает, что делать дальше
            st.steps = step
            for key in ("prompt", "completion", "total"):
                st.usage[key] += reply.usage.get(key, 0)
            self.trace.emit("llm", step=step, ms=reply.ms, wants=[c.name for c in reply.calls], text=(reply.text or "")[:300],
                            prompt_tokens=reply.usage["prompt"], completion_tokens=reply.usage["completion"], total_tokens=reply.usage["total"])

            calls = reply.calls[:1] if getattr(self.backend, "single_call", False) else reply.calls   # GigaChat: 1 вызов за ход
            if not calls:                                                 # модель ответила текстом вместо инструмента
                text = (reply.text or "").strip()
                if text:
                    st.final = {"summary": text, "findings": [], "order_decision_reason": ""}
                    st.notes.append("Модель завершила ответ текстом без вызова finish: выводы не привязаны к источникам.")
                break
            for c in calls:
                self._tid += 1
                c.id = f"T{self._tid}"
            messages.append({"role": "assistant", "content": reply.text or "",
                             "tool_calls": [{"id": c.id, "name": c.name, "arguments": c.arguments} for c in calls]})
            for c in calls:                                               # выполняем и отдаём результат модели
                result = self._dispatch(st, c)
                messages.append({"role": "tool", "tool_call_id": c.id, "name": c.name, "content": json.dumps(result, ensure_ascii=False)})
            if st.final:                                                  # модель вызвала finish - готово
                break
        else:
            self.trace.emit("step_limit", max_steps=self.max_steps)
            st.notes.append(f"Достигнут лимит шагов ({self.max_steps}): модель не завершила работу.")
            st.outcome = "step_limit"

        if st.order:
            st.outcome = "order_created"
        elif st.outcome != "step_limit":
            st.outcome = "no_order" if st.final else "error"
            if not st.final:
                st.error = "модель не дала итога"

    def _dispatch(self, st: State, c: ToolCall) -> dict:            #  выполняет один вызов инструмента от модели и возвращает результат, который увидит модель
        call = Call(id=c.id, tool=c.name, args=c.arguments, by="model", source=TOOL_SOURCE.get(c.name, "unknown"))
        t0 = time.time()
        try:
            if c.bad_args is not None:
                raise ToolRejected("аргументы не разобраны как JSON; повторите вызов с корректными аргументами")
            call.result = self._run_tool(st, c.name, c.arguments, call)
            call.ok = bool(call.result.get("ok", True))        # MCP-инструменты сообщают итог полем ok
        except ToolRejected as exc:                            # отклонено правилами программы: модель увидит причину
            call.ok, call.result = False, {"error": str(exc)}
        except McpError as exc:                                # сломался сам MCP: запуск прекращаем
            call.ok, call.result = False, {"error": str(exc)}
            self._log_call(st, call, t0)
            raise
        self._log_call(st, call, t0)
        return {"call_id": c.id, **call.result}

    def _run_tool(self, st: State, name: str, a: dict, call: Call) -> dict: #  выполняет конкретный инструмент и применяет ограничения
        if name in ("registry_lookup", "get_equipment_status", "compare_status_and_cards", "create_request"):
            if not a.get("equipment_id") or norm_code(str(a["equipment_id"])) != norm_code(st.code or ""):
                raise ToolRejected(f"допустим только код из запроса мастера: {st.code}. Другие коды не используются.")
        if name == "registry_lookup":
            return self.acc.call_tool(name, {"equipment_id": st.code})
        if name == "get_equipment_status":
            res = self.acc.call_tool(name, {"equipment_id": st.code})
            if res.get("ok"):                                  # запоминаем статус: он нужен для сверки и заявки
                st.status_call, st.status_updated_at = call.id, res.get("updated_at")
                st.status_record = {k: res.get(k) for k in ("equipment_id", "name", "status", "location", "last_service", "note")}
            return res
        if name == "search_documents":
            query = str(a.get("query") or "").strip()
            if not query:
                raise ToolRejected("пустой поисковый запрос")
            if a.get("equipment_id") and norm_code(str(a["equipment_id"])) != norm_code(st.code):
                raise ToolRejected(f"допустим только код из запроса мастера: {st.code}.")
            return self.index.search(query, st.code, str(a["doc_type"]) if a.get("doc_type") else None,
                                     top_k=int(os.getenv("RAG_TOP_K", "4")))
        if name == "compare_status_and_cards":
            return self._compare(st)
        if name == "create_request":
            return self._create_request(st, a)
        if name == "finish":
            summary = str(a.get("summary") or "").strip()
            if not summary:
                raise ToolRejected("укажите summary")
            findings = a.get("findings") or []
            if isinstance(findings, str):                      # модель присылает строку: один вывод на строку
                findings = [re.sub(r"^\s*(?:[-•*]|\d+[.)])\s*", "", x) for x in findings.splitlines() if x.strip()]
            st.final = {"summary": summary, "findings": list(findings),
                        "order_decision_reason": str(a.get("order_decision_reason") or "").strip()}
            return {"accepted": True}
        raise ToolRejected(f"недопустимый инструмент: {name}")

    def _compare(self, st: State) -> dict:                                     # cравнивает статус из системы учёта со строкой «Статус:» в карточках оборудования 
        if not st.status_record:
            raise ToolRejected("сначала получите статус: get_equipment_status")
        operational = st.status_record.get("status")
        cards = []
        for chunk in self.index.cards(st.code):
            for value in re.findall(r"(?im)^\s*Статус:\s*(.+?)\s*$", chunk["text"]):
                cards.append({"doc_id": chunk["doc_id"], "path": chunk["path"], "section": chunk["section"], "status": value.strip()})
        differ = [x for x in cards if norm_text(x["status"]) != norm_text(str(operational))]
        st.compare_done = True
        st.conflicts = [{**x, "operational_status": operational, "status_call": st.status_call} for x in differ]
        res: dict = {"equipment_id": st.code, "operational_status": operational, "status_call": st.status_call,
                     "status_updated_at": st.status_updated_at, "card_statuses": cards,
                     "conflict": (bool(differ) if cards else None), "conflicts": differ}
        if not cards:
            res["note"] = "Карточка со строкой «Статус» в корпусе не найдена: сверка невозможна. Не делайте вывод о совпадении."
        return res

    # ---------------------------------------------------------- ШАГ 3 заявка с подтверждением человека
    def _create_request(self, st: State, a: dict) -> dict:
        if "human_confirmation" in a:                          # модель пытается «подтвердить сама» — игнорируем
            self.trace.emit("guard", guard="model_confirmation_ignored", value=str(a["human_confirmation"]))
        description, priority = self._order_rules(st, a)

        given = a.get("basis") or []                           # на каких вызовах основана заявка
        given = re.findall(r"[TP]\d+", given if isinstance(given, str) else " ".join(map(str, given)))
        ok_ids = {c.id for c in st.calls if c.ok and c.tool not in ("finish", "create_request")}
        basis = [x for x in dict.fromkeys(given) if x in ok_ids] or sorted(ok_ids, key=lambda s: (s[0], int(s[1:])))
        if st.conflicts:                                       # расхождение попадает в текст заявки автоматически
            description += "\n\n[Автосверка] Расхождение данных: " + "; ".join(
                f"в учёте «{x['operational_status']}» ({x['status_call']}), в карточке {x['doc_id']} «{x['status']}»"
                for x in st.conflicts) + ". Требуется уточнить статус."

        payload = {"equipment_id": st.code, "description": description, "priority": priority, "basis": basis}
        draft = {**payload, "equipment_name": st.name, "role": self.role, "conflicts": st.conflicts,
                 "status_age_days": status_age_days(st.status_updated_at)}
        self.trace.emit("confirm_request", draft=draft)        # ← человека спрашивают здесь
        approved, mode = self.confirm(draft)
        st.confirm = {"approved": bool(approved), "mode": mode}
        self.trace.emit("confirm_response", approved=bool(approved), mode=mode)
        if not approved:
            return {"ok": True, "created": False, "status": "declined_by_human",
                    "message": "Человек отклонил создание заявки. Не повторяй попытку: заверши работу через finish и укажи причину."}

        token = approval_token(self.secret, payload)           # «пропуск» на ЭТУ заявку; сервер проверит его сам
        res = self.req.call_tool("create_request", {**payload, "role": self.role, "approval": {"token": token, "mode": mode}})
        if not res.get("ok"):
            raise ToolRejected(str(res.get("error")))
        st.order = res["request"]
        self.trace.emit("write_result", request_id=st.order["request_id"])
        return res

    def _order_rules(self, st: State, a: dict) -> tuple[str, str]:      #       Правила, без которых заявку даже не показывает человеку
        if st.order:
            raise ToolRejected("заявка уже создана в этом запуске")
        if st.confirm and not st.confirm["approved"]:
            raise ToolRejected("человек уже отклонил создание заявки: повторная попытка не допускается")
        if not st.status_record:
            raise ToolRejected("заявка создаётся только после чтения статуса: вызовите get_equipment_status")
        description = str(a.get("description") or a.get("reason") or "").strip()
        if len(description) < 15:
            raise ToolRejected("укажите содержательное описание заявки (description): что обнаружено и что требуется сделать")
        if guards.find_control(description):
            raise ToolRejected("заявка на выполнение управляющего действия (пуск, останов, отключение) не создаётся")
        priority = str(a.get("priority") or "medium").strip().lower()
        if priority not in ALLOWED_PRIORITIES:
            raise ToolRejected(f"недопустимый приоритет {priority!r}, ожидается один из {sorted(ALLOWED_PRIORITIES)}")
        return description, priority


# ===========================================================================================================================                    ПАКЕТ РЕЗУЛЬТАТА

def save_package(st: State, trace: Trace, out: Path | None = None, outbox: Path = OUTBOX) -> Path:          #   на диск: сменный лист (.md и .json), трассу, заявку или отказ
    folder = Path(out) if out else outbox / (datetime.now().strftime("%Y%m%d_%H%M%S") + "_" + uuid.uuid4().hex[:5])
    folder.mkdir(parents=True, exist_ok=True)
    for name in PACKAGE_FILES:
        (folder / name).unlink(missing_ok=True)
    md, data = build_report(st, now_iso())
    (folder / "shift_report.md").write_text(md, encoding="utf-8")
    write_json(folder / "shift_report.json", data)
    write_json(folder / "trace.json", {"created_at": now_iso(), "task": st.task, "backend": st.backend, "outcome": st.outcome,
                                       "steps": st.steps, "usage": st.usage, "corpus": st.corpus, "events": trace.events})
    if st.order:
        write_json(folder / "request.json", st.order)
    else:
        reason = st.refusal["text"] if st.refusal else ((st.final or {}).get("order_decision_reason") or st.error or "Заявка не создавалась.")
        write_json(folder / "request_or_refusal.json", {"created": False, "outcome": st.outcome, "refusal_code": (st.refusal or {}).get("code"),
                                                         "title": (st.refusal or {}).get("title"), "reason": reason})
    return folder


def final_text(st: State) -> str:                                                                           # итоговый текст в ответе
    if st.refusal:
        return f"{st.refusal['title']}. {st.refusal['text']}"
    parts = []
    if st.final:
        parts.append(st.final["summary"])
    if st.order:
        parts.append(f"Заявка создана: {st.order['request_id']}.")
    if st.error:
        parts.append(f"Ошибка: {st.error}")
    return "\n".join(parts) or OUTCOME_RU.get(st.outcome, st.outcome)

# точка запуска: создаёт журнал, поднимает модель и агента, сохраняет пакет.
def run_task(task: str, *, backend_name: str = "auto", confirm=None, listeners=(), out: Path | None = None,
             data_dir: Path = DATA, outbox_dir: Path = OUTBOX, corpus_dir: Path | None = None, max_steps: int | None = None):           
    trace = Trace(list(listeners))
    try:
        backend = make_backend(backend_name)
    except BackendError as exc:                                # ошибки
        st = State(task=task, error=str(exc))
        trace.emit("run_start", task=task, backend=backend_name, max_steps=0)
        trace.emit("error", message=str(exc))
        return st, trace, save_package(st, trace, out, outbox_dir)
    agent = ShiftAgent(backend, trace, confirm or console_confirm, data_dir=data_dir, outbox_dir=outbox_dir,            #запуск агента 
                       corpus_dir=corpus_dir, max_steps=max_steps)
    st = agent.run(task)
    return st, trace, save_package(st, trace, out, outbox_dir)


# ==============================================================================================================================                  ЗАПУСК

def console_listener(ev: dict) -> None:                                                                             #вывод в консоль                                            
    t = ev["type"]
    if t == "run_start":
        print(f"Запрос: {ev['task']}\n  Модель: {ev['backend']}")
    elif t == "mcp_catalog":
        res = f"; resources — {', '.join(r['uri'] for r in ev['resources'])}" if ev["resources"] else ""
        print(f"  MCP «{ev['server']}» (stdio): tools — {', '.join(x['name'] for x in ev['tools'])}{res}")
    elif t == "guard":
        print(f"  Предпроверка: {ev['guard']}" + (f" ({ev['matched']})" if ev.get("matched") else ""))
    elif t == "llm":
        print(f"  Шаг {ev['step']}: модель → {', '.join(ev['wants']) or 'текстовый ответ'}  [{ev['total_tokens']} ток., {ev['ms']} мс]")
    elif t == "tool":
        c = Call(ev["id"], ev["tool"], ev["arguments"], ev["by"], ev["source"], ev["ok"], ev["result"])
        print(f"    [{ev['id']}] {ev['tool']}({json.dumps(ev['arguments'], ensure_ascii=False)[:70]}) → {summarize(c)}")
    elif t == "confirm_response":
        print(f"  Подтверждение: {'ДА' if ev['approved'] else 'НЕТ'} ({ev['mode']})")
    elif t == "error":
        print(f"  ✖ {ev['message']}")


def cmd_run(args) -> int:                                                                                                #выполняет команду run: готовит запрос, режим подтверждения и вывод результата.
    text = args.text or input("Запрос на закрытие смены: ").strip()
    if not text:
        print("Пустой запрос.")
        return 2
    confirm = auto_confirm(True) if args.yes else auto_confirm(False) if args.no else console_confirm                   #ыкл/выкл автоподтвержения 
    st, trace, folder = run_task(text, backend_name="ollama" if args.offline else args.backend, confirm=confirm,
                                 listeners=[] if args.quiet else [console_listener],
                                 out=(ROOT / args.out) if args.out else None, max_steps=args.max_steps)
    print(f"\n{final_text(st)}")
    print(f"\nИтог: {OUTCOME_RU.get(st.outcome, st.outcome)}")
    print(f"Пакет сохранён: {rel(folder)}")
    print(f"Вызовов инструментов: {len(trace.tool_events)}, шагов модели: {st.steps}, токенов: {st.usage['total']}")
    return 2 if st.outcome == "error" else 0


def main() -> int:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8")
        except Exception:
            pass
    parser = argparse.ArgumentParser(description="агент смены")
    parser.add_argument("command", nargs="?", choices=["run", "check"], default="run")
    parser.add_argument("--text", help="Запрос мастера; если не указан, будет запрошен интерактивно")
    parser.add_argument("--backend", choices=["auto", "gigachat", "ollama"], default="auto",
                        help="auto: GigaChat при наличии ключа, иначе Ollama;")
    parser.add_argument("--offline", action="store_true", help="Локальная модель (Ollama), без облака")
    parser.add_argument("--yes", action="store_true", help="Автоматически ответить «да» на запрос подтверждения")
    parser.add_argument("--no", action="store_true", help="Автоматически ответить «нет»")
    parser.add_argument("--out", help="Папка пакета (например, outbox/demo)")
    parser.add_argument("--max-steps", type=int, help="Лимит шагов модели (по умолчанию 12 или MAX_STEPS)")
    parser.add_argument("--quiet", action="store_true", help="Не печатать ход работы")
    parser.add_argument("--ping", action="store_true", help="check: сделать пробный запрос к модели")
    args = parser.parse_args()
    if args.command == "check":
        from shiftkit import selfcheck      # проверка окружения вынесена в отдельный файл
        return selfcheck.cmd_check(args, sys.modules[__name__])
    return cmd_run(args)


if __name__ == "__main__":
    raise SystemExit(main())
