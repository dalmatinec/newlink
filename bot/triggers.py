"""Когда в чате начинать поиск.

Строгие слова (трек, song…): ищем всегда, если ничего нет, честно отвечаем «Не нашёл».
Мягкие (найти, найди): так часто говорят и в обычной речи («найти бы работу»), поэтому бот молчит,
если в сообщении вопрос, запрос длинный, это ответ другому человеку или ничего не нашлось.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

STRICT = ("трек", "track", "song", "песня", "песню")
SOFT = ("найти", "найди", "найдите")
_WORD = re.compile(r"^\s*(@\w+|[^\s,:]+)[\s,:]+(.+)$", re.S)


@dataclass(frozen=True)
class Trigger:
    query: str
    strict: bool


def parse(text: str | None, bot_username: str = "", reply_to_other: bool = False) -> Trigger | None:
    if not text:
        return None
    m = _WORD.match(text)
    if not m:
        return None
    word, rest = m.group(1).lower(), " ".join(m.group(2).split())
    if word.startswith("@"):
        strict = bot_username and word[1:] == bot_username.lower()
        if not strict:
            return None
        # «@бот трек асха» тоже работает
        inner = parse(rest, bot_username)
        rest = inner.query if inner else rest
        strict = True
    elif word in STRICT:
        strict = True
    elif word in SOFT:
        strict = False
        if "?" in rest or len(rest) > 60 or reply_to_other:
            return None
    else:
        return None
    if not 2 <= len(rest) <= 100:
        return None
    return Trigger(rest, strict)


def normalize(query: str) -> str:
    """Ключ для кэша: регистр, ё, лишние знаки не важны."""
    q = query.lower().replace("ё", "е")
    q = re.sub(r"[^\w\s]", " ", q)
    return " ".join(q.split())
