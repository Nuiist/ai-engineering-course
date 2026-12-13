"""Реестр оборудования и поиск ЛИТЕРАЛЬНЫХ упоминаний кодов в тексте запроса.

Существование единицы подтверждает не этот модуль, а MCP-сервер учёта; здесь только
выделяются кандидаты.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path

from .textutil import norm_code, norm_text

# Токен вида ЛЕТТЕРЫ-часть-часть, где есть хотя бы одна цифра (НМ-205, КТ-500.2, PUMP-99).
_TOKEN_RE = re.compile(r"(?<![\w-])[a-zа-я]+(?:-[a-zа-я0-9][a-zа-я0-9.]*)+")
_TOKEN_NOHYPHEN_RE = re.compile(r"(?<![\w-])[a-zа-я]{2,6}\d+(?:\.\d+)?(?![\w-])")  # НМ205, PUMP07: вид кода, но в реестре такого нет


@dataclass(frozen=True)
class Mention:
    kind: str                 # "registry" - точное совпадение с реестром; "token" - похоже на код
    raw: str                  # как написано в запросе
    canonical: str | None     # код из реестра (для kind="registry")
    start: int
    end: int


class Registry:
    def __init__(self, entries: list[dict]) -> None:
        self.entries = list(entries)
        self._by = {norm_code(e["id"]): e for e in self.entries}

    @classmethod
    def load(cls, path: Path) -> "Registry":
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        return cls(data.get("equipment", []))

    def get(self, code: str) -> dict | None:
        return self._by.get(norm_code(code))

    def mentions(self, text: str) -> list[Mention]:
        nt = norm_text(text)
        src = text if len(nt) == len(text) else nt
        hits: list[Mention] = []
        for e in sorted(self.entries, key=lambda x: -len(x["id"])):
            nid = norm_text(e["id"])
            pat = re.compile(r"(?<![0-9a-zа-я])" + re.escape(nid) + r"(?![0-9a-zа-я]|[-.][0-9a-zа-я])")
            for m in pat.finditer(nt):
                if any(m.start() < h.end and m.end() > h.start for h in hits):
                    continue
                hits.append(Mention("registry", src[m.start():m.end()], e["id"], m.start(), m.end()))
        tokens: list[Mention] = []
        for m in _TOKEN_RE.finditer(nt):
            tok = m.group(0).rstrip(".")
            if not re.search(r"\d", tok):
                continue
            s, e_ = m.start(), m.start() + len(tok)
            if any(s < h.end and e_ > h.start for h in hits):
                continue
            tokens.append(Mention("token", src[s:e_], None, s, e_))
        for m in _TOKEN_NOHYPHEN_RE.finditer(nt):
            s, e_ = m.span()
            if any(s < t.end and e_ > t.start for t in hits + tokens):
                continue
            tokens.append(Mention("token", src[s:e_], None, s, e_))
        return sorted(hits + tokens, key=lambda x: x.start)
