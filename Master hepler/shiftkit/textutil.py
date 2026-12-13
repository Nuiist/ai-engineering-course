"""Нормализация текста и кодов оборудования"""
from __future__ import annotations

import re

_DASHES = "\u2010\u2011\u2012\u2013\u2014\u2212"


def norm_text(s: str) -> str:       #           Нижний регистр, ё=е, все виды тире = «-». Длина строки не меняется. 

    s = str(s).lower().replace("ё", "е")
    for d in _DASHES:
        s = s.replace(d, "-")
    return s


def norm_code(s: str) -> str:                   #       сравнение кодов
    return re.sub(r"\s+", "", norm_text(s))
