"""
Модуль 2, практика 1 — промпт-дизайн для классификации обращений.

Задача: разложить обращения сотрудников ПромТеха по четырём категориям —
регламент / доступ / инцидент / документация. Это первый шаг маршрутизации:
от категории зависит, кому обращение уедет.

ТВОЯ РАБОТА — писать ТЕКСТ промптов (TODO 1-3). Код, который вызывает модель
и считает точность, уже готов.

Запуск (из папки module_02):
    python prompt_lab.py
"""

import json
import os
from pathlib import Path

from dotenv import load_dotenv
from gigachat import GigaChat

import token_tracker

load_dotenv(Path(__file__).resolve().parent.parent / ".env")

CATEGORIES = ["регламент", "доступ", "инцидент", "документация"]

DATA = json.loads(
    (Path(__file__).resolve().parent / "data" / "tickets.json").read_text(encoding="utf-8")
)
TICKETS = DATA["tickets"]

# ====================================================================
# НАСТРОЙКИ СТУДЕНТА — пиши ТЕКСТ промптов
# ====================================================================

# TODO 1: zero-shot — инструкция без примеров.
ZERO_SHOT = (
    "Определи категорию обращения сотрудника промышленного предприятия.\n"
    "Категории:\n"
    "- регламент: вопросы о порядке действий, сроках, подписаниях, процедурах.\n"
    "- доступ: просьбы выдать, восстановить или изменить доступ к системе, папке, "
    "оборудованию, учётной записи.\n"
    "- инцидент: оборудование сломалось, остановилось, работает неправильно, "
    "есть утечка, ошибка, аварийный сигнал.\n"
    "- документация: просьба найти, прислать или показать документ, инструкцию, "
    "чертёж, паспорт, схему.\n"
    "Если в тексте есть слово «инцидент», но человек спрашивает про срок, "
    "оформление или порядок — это регламент.\n"
    "Ответь ОДНИМ словом из списка: регламент, доступ, инцидент, документация. "
    "Без пояснений, знаков препинания и кавычек."
)

# TODO 2: few-shot — та же инструкция, но с примерами.
FEW_SHOT = """Определи категорию обращения сотрудника промышленного предприятия.

Категории:
- регламент: порядок действий, сроки, подписания, процедуры.
- доступ: выдать, восстановить или изменить доступ.
- инцидент: поломка, остановка, нештатная работа оборудования.
- документация: найти, прислать или показать документ.

Если в тексте есть слово «инцидент», но человек спрашивает про срок или оформление — это регламент.

Ответь ОДНИМ словом из списка: регламент, доступ, инцидент, документация.

Примеры:
Обращение: "Станок ЧПУ выдаёт ошибку шпинделя и встал" -> инцидент
Обращение: "Заведите учётную запись новому технологу" -> доступ
Обращение: "В какой срок нужно оформить карточку инцидента после остановки?" -> регламент
Обращение: "Где посмотреть актуальную версию инструкции по охране труда" -> документация
Обращение: "Не могу зайти в MES, учётная запись заблокирована" -> доступ
Обращение: "Насос НМ-205 подтекает, нужна бригада" -> инцидент
"""

# TODO 3 (бонус «+», по желанию): chain-of-thought.
# Если не хочешь тратить дополнительные вызовы модели, поставь COT = "".
COT = (
    "Определи категорию обращения сотрудника промышленного предприятия.\n"
    "Категории: регламент, доступ, инцидент, документация.\n"
    "Сначала одним предложением рассуди, чего хочет человек: узнать порядок, "
    "получить доступ, сообщить о поломке или найти документ.\n"
    "Затем выведи ровно одну строку: Категория: <одно слово из списка>.\n"
    "Не добавляй других строк после этой строки."
)

# ====================================================================
# КОД НИЖЕ УЖЕ РАБОТАЕТ — менять не нужно, но прочитай
# ====================================================================


def build_message(strategy_prompt: str, text: str) -> str:
    """Склеивает промпт-стратегию с конкретным обращением."""
    return f'{strategy_prompt}\n\nОбращение: "{text}"'


def pick_category(response: str) -> str:
    """Достаёт категорию из ответа модели.

    Модель почти никогда не отвечает ровно одним словом: добавляет пояснения,
    точки, кавычки. В CoT-режиме ответ вообще идёт после слова «Категория:».
    Поэтому ответ приходится разбирать, а не сравнивать напрямую.
    """
    text = response.lower()

    # Для CoT берём часть после последнего упоминания слова "категория".
    if "категория" in text:
        text = text.rsplit("категория", 1)[1]

    found = [(text.find(c), c) for c in CATEGORIES if c in text]

    if not found:
        return "не определено"

    found.sort()
    return found[0][1]


def classify(strategy_prompt: str, text: str) -> str:
    """Спрашивает GigaChat и возвращает распознанную категорию."""
    credentials = os.getenv("GIGACHAT_CREDENTIALS")
    if not credentials:
        raise ValueError("GIGACHAT_CREDENTIALS не найден в .env")

    with GigaChat(
        credentials=credentials,
        scope=os.getenv("GIGACHAT_SCOPE", "GIGACHAT_API_PERS"),
        verify_ssl_certs=False,
    ) as client:
        response = client.chat(
            {
                "messages": [
                    {
                        "role": "user",
                        "content": build_message(strategy_prompt, text),
                    }
                ],
                "model": "GigaChat",
                "temperature": 0.0,
                "max_tokens": 200,
            }
        )

    usage = response.usage
    token_tracker.record(
        "GigaChat",
        usage.prompt_tokens,
        usage.completion_tokens,
        quiet=True,
    )

    return pick_category(response.choices[0].message.content or "")


def evaluate(name: str, strategy_prompt: str) -> tuple:
    """Прогоняет стратегию по всем обращениям. Возвращает (верно, всего, ошибки)."""
    print(f"\n=== {name} ===")

    correct = 0
    errors = []

    for t in TICKETS:
        prediction = classify(strategy_prompt, t["text"])
        ok = prediction == t["category"]

        if ok:
            correct += 1
        else:
            errors.append((t["text"], t["category"], prediction))

        mark = "OK" if ok else " X"
        print(
            f"  {mark}  {t['text'][:46]:<46} -> {prediction:<13} "
            f"(верно: {t['category']})"
        )

    print(f"  ИТОГО {name}: {correct}/{len(TICKETS)}")
    return correct, len(TICKETS), errors


def main():
    if "___" in FEW_SHOT:
        print("В FEW_SHOT остались ___ — заполни примеры (TODO 2) и сохрани файл.")
        return

    results = {
        "zero-shot": evaluate("zero-shot", ZERO_SHOT),
        "few-shot": evaluate("few-shot", FEW_SHOT),
    }

    if COT.strip():
        results["CoT"] = evaluate("CoT", COT)

    print("\n" + "=" * 60)
    print("СРАВНЕНИЕ СТРАТЕГИЙ")
    print("=" * 60)

    for name, (correct, total, _) in results.items():
        print(f"  {name:<12} {correct}/{total}   ({correct / total * 100:.0f}%)")

    print("\nНа чём ошибались:")
    any_error = False

    for name, (_, _, errors) in results.items():
        for text, truth, pred in errors:
            any_error = True
            print(f"  [{name}] «{text[:42]}...»")
            print(f"           ждали: {truth}, получили: {pred}")

    if not any_error:
        print("  ошибок нет")

    token_tracker.print_report()


if __name__ == "__main__":
    main()