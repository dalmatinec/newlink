"""Обязательная подписка на каналы и чаты. Включается в панели, по умолчанию выключена.

Чтобы проверять подписчиков канала, бот должен быть в нём админом. Если проверить не получается
(бота сняли с админки), человека не блокируем: из-за ошибки настройки бот не должен перестать работать.

Каналы клиентов часто даются просто ссылкой, без админки для бота. Такие ссылки показываются один раз:
после кнопки Проверить человек их больше не видит.
"""

from __future__ import annotations

import logging
import time

from aiogram import Bot
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from bot.db import Database

log = logging.getLogger(__name__)

TEXT = "Чтобы пользоваться ботом, подпишитесь на каналы ниже и нажмите Проверить."
OK_FOR = 600                      # после успешной проверки 10 минут не проверяем снова
_ok: dict[int, float] = {}


async def missing(bot: Bot, db: Database, user_id: int, fresh: bool = False) -> list:
    """Каналы, на которые человек не подписан. Пусто, если подписка выключена или всё в порядке."""
    if not db.num("sub_on"):
        return []
    if not fresh and time.time() - _ok.get(user_id, 0) < OK_FOR:
        return []
    out = []
    seen = await db.sub_seen(user_id)
    unchecked = []
    for sub in await db.subs():
        if not sub["checked"]:
            if sub["chat_id"] not in seen:
                unchecked.append(sub)
            continue
        try:
            member = await bot.get_chat_member(sub["chat_id"], user_id)
        except (TelegramBadRequest, TelegramForbiddenError) as exc:
            log.warning("подписку на %s проверить не удалось: %s", sub["title"] or sub["chat_id"], exc)
            continue
        if member.status in ("left", "kicked") or (member.status == "restricted"
                                                   and not getattr(member, "is_member", True)):
            out.append(sub)
    if fresh and unchecked:          # нажал Проверить: ссылки без проверки считаем выполненными
        await db.mark_sub_seen(user_id, [s["chat_id"] for s in unchecked])
    elif unchecked:
        out += unchecked
    if not out:
        _ok[user_id] = time.time()
    return out


def keyboard(subs: list) -> InlineKeyboardMarkup:
    rows = [[InlineKeyboardButton(text=f"📢 {s['title'] or 'Канал'}"[:60], url=s["link"])] for s in subs]
    rows.append([InlineKeyboardButton(text="✅ Проверить", callback_data="sub:check")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def forget(user_id: int) -> None:
    _ok.pop(user_id, None)
