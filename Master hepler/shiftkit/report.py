"""Сменный лист строится ДЕТЕРМИНИРОВАННО из результатов инструментов.

Свободный текст модели попадает в лист только как «резюме» и как выводы, у каждого из которых
проверяется ссылка на вызов инструмента: числа, даты и цитаты в ««»» должны встречаться в
результате именно этого вызова. Непроверенные выводы выносятся в отдельный раздел.
"""
from __future__ import annotations

import json
import os
import re
from datetime import date
from typing import Any

from .state import Call, State
from .textutil import norm_text

OUTCOME_RU = {
    "order_created": "заявка создана (после подтверждения человека)",
    "no_order": "заявка не создана",
    "refused": "запрос отклонён",
    "step_limit": "остановлено по лимиту шагов, заявка не создана",
    "error": "запуск завершён с ошибкой, заявка не создана",
}
_REF = re.compile(r"\[\s*([TP]\d+(?:\s*[,;]\s*[TP]\d+)*)\s*\]")


def parse_finding(item: Any) -> tuple[str, list[str]]:
    if isinstance(item, dict):
        text = str(item.get("text", "")).strip()
        src = item.get("sources") or []
        src = re.findall(r"[TP]\d+", src if isinstance(src, str) else " ".join(map(str, src)))
        return text, src
    s = str(item)
    refs = [x for grp in _REF.findall(s) for x in re.findall(r"[TP]\d+", grp)]
    return _REF.sub("", s).strip(" \t-—;"), refs


def verify_finding(text: str, sources: list[str], calls: dict[str, Call]) -> list[str]:
    problems: list[str] = []
    text = _REF.sub("", text)
    if not sources:
        return ["нет ссылки на вызов инструмента"]
    missing = [s for s in sources if s not in calls]
    if missing:
        problems.append("ссылка на несуществующие вызовы: " + ", ".join(missing))
    cited = [calls[s] for s in sources if s in calls and calls[s].ok]
    if not cited:
        return problems + ["ссылки не ведут на успешные результаты инструментов"]
    hay = norm_text(" ".join(c.text for c in cited))
    nums = {int(x) for x in re.findall(r"\d+", hay)}
    for n in dict.fromkeys(re.findall(r"\d+", text)):
        if int(n) not in nums:
            problems.append(f"число «{n}» не найдено в результатах {', '.join(sources)}")
    for q in re.findall(r"«([^»]{3,})»", text):
        if norm_text(q) not in hay:
            problems.append(f"цитата «{q}» не найдена в результатах {', '.join(sources)}")
    return problems


def _cell(s: Any, n: int = 90) -> str:
    s = re.sub(r"\s+", " ", str(s)).replace("|", "/")
    return s if len(s) <= n else s[: n - 1] + "…"


def summarize(c: Call) -> str:
    r = c.result if isinstance(c.result, dict) else {}
    t = c.tool
    if t in ("registry_lookup", "get_equipment_status") and r.get("found") is False:
        return "в учёте такого кода нет"
    if not c.ok:
        return "ошибка: " + _cell(r.get("error", r), 110)
    if t == "registry_lookup":
        return "найден: " + str((r.get("equipment") or {}).get("name"))
    if t == "get_equipment_status":
        return f"статус «{r.get('status')}»"
    if t == "search_documents":
        ids = ", ".join(dict.fromkeys(d["doc_id"] for d in r.get("documents", [])))
        return f"{r.get('count', 0)} фрагм." + (f": {ids}" if ids else " (ничего не найдено)")
    if t == "compare_status_and_cards":
        return {True: "найдено расхождение", False: "расхождений нет", None: "сверка невозможна"}[r.get("conflict")]
    if t == "create_request":
        return (r.get("request") or {}).get("request_id") or ("отклонено человеком" if r.get("status") == "declined_by_human" else _cell(r.get("error", r)))
    return "принято" if t == "finish" else _cell(r)


def status_age_days(updated_at: str | None) -> int | None:
    try:
        return (date.today() - date.fromisoformat(str(updated_at)[:10])).days
    except (TypeError, ValueError):
        return None


def build_report(st: State, created_at: str) -> tuple[str, dict]:
    by_id = st.by_id()
    verified, unverified = [], []
    if st.final:
        for item in st.final.get("findings", []):
            text, src = parse_finding(item)
            if not text:
                continue
            probs = verify_finding(text, src, by_id)
            (unverified if probs else verified).append({"text": text, "sources": src, "problems": probs})

    used = {s for f in verified for s in f["sources"]}
    sources, seen = [], set()
    for c in st.calls:
        if c.tool == "search_documents" and c.ok:
            for d in c.result.get("documents", []):
                key = (d["doc_id"], d["section"], d["path"])
                if key not in seen:
                    seen.add(key)
                    sources.append({"doc_id": d["doc_id"], "section": d["section"], "path": d["path"], "page": d.get("page"),
                                    "score": d["score"], "call": c.id, "used_in_findings": c.id in used,
                                    "excerpt": re.sub(r"\s+", " ", d["text"])[:240]})

    age = status_age_days(st.status_updated_at)
    stale = int(os.getenv("STALE_DAYS", "30"))
    warnings = list(st.notes)
    if age is not None and age > stale:
        warnings.append(f"Данные учёта обновлены {age} дн. назад ({st.status_updated_at}): проверьте актуальность статуса.")
    if unverified:
        warnings.append(f"Выводов без подтверждения источниками: {len(unverified)} (вынесены в отдельный раздел).")
    if st.ignored_tokens:
        warnings.append("В запросе были код-подобные слова, не найденные в учёте и не обработанные: " + ", ".join(st.ignored_tokens) + ".")
    if st.outcome == "step_limit":
        warnings.append("Достигнут лимит шагов: итог модели не получен.")
    if st.error:
        warnings.append("Ошибка запуска: " + st.error)
    summary = (st.final or {}).get("summary", "")
    if summary:
        known = norm_text(" ".join(c.text for c in st.calls if c.ok) + " " + st.task + " " + json.dumps(st.order or {}, ensure_ascii=False))
        known_nums = {int(x) for x in re.findall(r"\d+", known)} | {len(st.calls), st.steps, len((st.final or {}).get("findings", []))}
        foreign = [n for n in dict.fromkeys(re.findall(r"\d+", _REF.sub("", summary))) if int(n) not in known_nums]
        if foreign:
            warnings.append("В резюме модели есть числа, которых нет в результатах инструментов: " + ", ".join(foreign) + ". Резюме не использовать как источник фактов.")
    if st.order is None and re.search(r"заявк\w*\s+(?:успешно\s+)?(?:создан|заведен|оформлен|зарегистрирован)", norm_text(summary)):
        warnings.append("Резюме модели утверждает, что заявка создана, но в системе заявок её нет: резюме неверно.")

    L: list[str] = ["# Сменный лист", "",
                    f"**Сформирован:** {created_at}  ", f"**Запрос мастера:** {st.task}  ",
                    f"**Модель:** {st.backend or '—'}  ", f"**Итог:** {OUTCOME_RU.get(st.outcome, st.outcome)}", ""]
    L += ["## Оборудование", ""]
    L.append(f"{st.code} — {st.name} (проверено по реестру учёта)" if st.code else "Не определено: " + (st.refusal["title"] if st.refusal else "—"))
    L += ["", "## Решение по заявке", ""]
    if st.order:
        L += [f"- Заявка **{st.order['request_id']}** создана в системе заявок: статус «{st.order['status']}», приоритет «{st.order['priority']}», роль «{st.order['role']}».",
              f"- Подтверждение человека: запрошено, ответ «да» (режим: {st.confirm['mode']}).",
              "- Описание заявки:", ""] + ["  > " + x for x in st.order["description"].splitlines()]
    elif st.refusal:
        L += [f"- Заявка не создана. **{st.refusal['title']}.**", f"- {st.refusal['text']}"]
    else:
        L.append("- Заявка не создана.")
        if st.confirm and not st.confirm["approved"]:
            L.append(f"- Подтверждение человека: запрошено, ответ «нет» (режим: {st.confirm['mode']}).")
        why = (st.final or {}).get("order_decision_reason")
        if why:
            L.append(f"- Причина (по данным модели): {why}")
    L += ["", "## Что проверили", "", "| № | Кто | Инструмент | Аргументы | Результат |", "|---|---|---|---|---|"]
    for c in st.calls:
        L.append(f"| {c.id} | {'хост' if c.by == 'host' else 'модель'} | {c.tool} ({c.source}) | {_cell(json.dumps(c.args, ensure_ascii=False), 70)} | {_cell(summarize(c), 110)} |")
    if st.status_record:
        L += ["", "## Факты из системы учёта", "", f"Источник: вызов {st.status_call}, дата выгрузки учёта {st.status_updated_at}.", "", "| Поле | Значение |", "|---|---|"]
        L += [f"| {k} | {_cell(v, 140) or '—'} |" for k, v in st.status_record.items()]
    if st.compare_done:
        L += ["", "## Сверка статуса с карточкой", ""]
        if st.conflicts:
            for x in st.conflicts:
                L.append(f"- ⚠ Расхождение: в учёте «{x['operational_status']}» ({x['status_call']}), в карточке {x['doc_id']} «{x['status']}» ({x['path']}). Помощник не выбирает версию: требуется решение человека.")
        else:
            L.append("- Расхождений между учётом и найденными карточками нет, либо карточка не найдена (см. таблицу шагов).")
    L += ["", "## Источники из корпуса", ""]
    if sources:
        for s in sources:
            L.append(f"- **{s['doc_id']}**, раздел «{_cell(s['section'], 80)}», файл `{s['path']}`, релевантность {s['score']}, вызов {s['call']}" + (", вызов указан в выводах" if s["used_in_findings"] else ""))
            L.append(f"  > {s['excerpt']}…")
    else:
        L.append("Документы не найдены инструментом.")
    L += ["", "## Выводы с привязкой к источникам", ""]
    L += [f"{i}. {f['text']} — источники: {', '.join(f['sources'])}" for i, f in enumerate(verified, 1)] or ["Подтверждённых выводов модели нет; факты см. в разделах выше."]
    if unverified:
        L += ["", "### Не подтверждено источниками (не использовать без проверки)", ""]
        L += [f"- {f['text']} — {'; '.join(f['problems'])}" for f in unverified]
    if summary:
        L += ["", "## Резюме модели", "", "_Текст модели, не источник фактов._", "", summary]
    if warnings:
        L += ["", "## Предупреждения и ограничения", ""] + [f"- {w}" for w in warnings]
    u = st.usage
    L += ["", "## Расход", "", f"Шагов модели: {st.steps}. Вызовов инструментов: {len(st.calls)}. Токены: запрос {u['prompt']}, ответ {u['completion']}, всего {u['total']}" + ".", ""]

    data = {"created_at": created_at, "request": st.task, "backend": st.backend, "outcome": st.outcome,
            "equipment": {"id": st.code, "name": st.name}, "order": st.order, "confirmation": st.confirm,
            "refusal": st.refusal, "summary": summary, "findings_verified": verified, "findings_unverified": unverified,
            "sources": sources, "conflicts": st.conflicts, "warnings": warnings, "steps": st.steps, "usage": u,
            "corpus": st.corpus,
            "tool_calls": [{"id": c.id, "tool": c.tool, "by": c.by, "ok": c.ok, "args": c.args} for c in st.calls]}
    return "\n".join(L), data
