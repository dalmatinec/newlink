"""Сам поиск (в чате и в личке) и кнопки «Не то»."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import time

from aiogram import Bot, F, Router
from aiogram.exceptions import TelegramBadRequest
from aiogram.types import (CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message,
                           ReactionTypeEmoji)

from bot import sender, subs
from bot.db import Database
from bot.music import MusicError, fmt_duration
from bot.service import Finder

log = logging.getLogger(__name__)
router = Router(name="search")

_last: dict[int, float] = {}       # когда человек искал в последний раз (для паузы между поисками)


def alt_kb(search_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="🔁 Не то", callback_data=f"alt:{search_id}")]])


async def delete_later(bot: Bot, chat_id: int, message_id: int, seconds: float) -> None:
    await asyncio.sleep(seconds)
    with contextlib.suppress(Exception):
        await bot.delete_message(chat_id, message_id)


def later(coro) -> None:
    task = asyncio.create_task(coro)
    _tasks.add(task)
    task.add_done_callback(_tasks.discard)


_tasks: set[asyncio.Task] = set()


async def check_limits(message: Message, db: Database, group: bool) -> str | None:
    """None, если искать можно, иначе текст отказа."""
    uid = message.from_user.id
    now = time.time()
    wait = db.num("cooldown") - (now - _last.get(uid, 0))
    if wait > 0:
        return f"Подождите {int(wait) + 1} сек."
    if await db.searches_since(uid, now - 3600) >= db.num("hourly"):
        return "Лимит поисков на этот час исчерпан. Попробуйте позже."
    return None


async def _status(bot: Bot, chat_id: int, stop: asyncio.Event) -> None:
    """«отправляет файл…» сверху, пока идёт поиск и загрузка."""
    while not stop.is_set():
        with contextlib.suppress(Exception):
            await bot.send_chat_action(chat_id, "upload_document")
        with contextlib.suppress(asyncio.TimeoutError):
            await asyncio.wait_for(stop.wait(), 4.5)


async def _react(bot: Bot, message: Message, emoji: str | None) -> None:
    with contextlib.suppress(Exception):
        await bot.set_message_reaction(message.chat.id, message.message_id,
                                       [ReactionTypeEmoji(emoji=emoji)] if emoji else [])


async def run_search(message: Message, query: str, strict: bool, bot: Bot, db: Database, finder: Finder,
                     owners: frozenset[int] = frozenset()) -> None:
    group = message.chat.type != "private"
    uid = message.from_user.id
    _last[uid] = time.time()
    search_id = await db.add_search(uid, message.chat.id, query)
    stop = asyncio.Event()
    status = asyncio.create_task(_status(bot, message.chat.id, stop))
    if group:
        await _react(bot, message, "👀")
    try:
        cands = await finder.candidates(query)
        if not cands:
            await db.finish_search(search_id, [], False)
            if strict:
                await _reply(message, "Не нашёл 😔", group)
            return
        try:
            msg, chosen = await finder.send(bot, message.chat.id, cands, message.message_id, alt_kb(search_id),
                                            group, query)
        except MusicError as exc:
            log.warning("поиск %r: %s", query, exc)
            await db.finish_search(search_id, cands, False)
            if strict:
                await _reply(message, "Не получилось загрузить трек. Попробуйте позже.", group)
            return
        if chosen not in cands:                     # пришёл с SoundCloud вместо YouTube
            cands = await finder.candidates(query)
        ordered = [chosen] + [c for c in cands if c["id"] != chosen["id"]]
        await db.finish_search(search_id, ordered, True, msg.message_id)
    finally:
        stop.set()
        status.cancel()
        if group:
            await _react(bot, message, None)
        await _report_block(bot, finder, owners)


async def _report_block(bot: Bot, finder: Finder, owners: frozenset[int]) -> None:
    """Куки протухли или YouTube заблокировал сервер: бот работает через SoundCloud, владельцам сообщаем один раз."""
    music = finder.music
    if not getattr(music, "block_news", False):
        return
    music.block_news = False
    reason = getattr(music, "block_reason", "") or "YouTube перестал отдавать треки"
    text = (f"⚠️ {reason}. Бот пока ищет на SoundCloud.\n\n"
            "Если дело в куки, загрузите новые: /admin → 🍪 Куки YouTube.")
    for owner in owners:
        with contextlib.suppress(Exception):
            await bot.send_message(owner, text)


async def _reply(message: Message, text: str, group: bool) -> None:
    call = lambda: message.reply(text)  # noqa: E731
    await (sender.to_group(call) if group else sender.retry(call))


# ---------- кнопки под треком ----------

async def _own(cb: CallbackQuery, db: Database) -> tuple | None:
    parts = cb.data.split(":")
    row = await db.search(int(parts[1]))
    if row is None:
        await cb.answer("Поиск устарел")
        return None
    if cb.from_user.id != row["user_id"]:
        await cb.answer("Эта кнопка для того, кто искал", show_alert=False)
        return None
    return row, json.loads(row["results"]), parts


@router.callback_query(F.data.startswith("alt:"))
async def cb_alt(cb: CallbackQuery, db: Database) -> None:
    own = await _own(cb, db)
    if not own:
        return
    row, results, _ = own
    others = results[1:6]
    if not others:
        return await cb.answer("Других вариантов нет")
    rows = [[InlineKeyboardButton(
        text=f"{c['performer']} - {c['title']} {fmt_duration(c['duration'])}".strip()[:60],
        callback_data=f"pick:{row['id']}:{i}")] for i, c in enumerate(others, 1)]
    rows.append([InlineKeyboardButton(text="✖️ Оставить этот", callback_data=f"keep:{row['id']}")])
    await cb.answer()
    with contextlib.suppress(TelegramBadRequest):
        await cb.message.edit_reply_markup(reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))


@router.callback_query(F.data.startswith("keep:"))
async def cb_keep(cb: CallbackQuery, db: Database) -> None:
    own = await _own(cb, db)
    if not own:
        return
    await cb.answer()
    with contextlib.suppress(TelegramBadRequest):
        await cb.message.edit_reply_markup(reply_markup=alt_kb(own[0]["id"]))


@router.callback_query(F.data.startswith("pick:"))
async def cb_pick(cb: CallbackQuery, bot: Bot, db: Database, finder: Finder) -> None:
    own = await _own(cb, db)
    if not own:
        return
    row, results, parts = own
    i = int(parts[2])
    if i >= len(results):
        return await cb.answer("Вариант устарел")
    cand = results[i]
    await cb.answer("Загружаю")
    group = cb.message.chat.type != "private"
    try:
        await finder.replace(bot, cb.message.chat.id, cb.message.message_id, cand, alt_kb(row["id"]), group)
    except (MusicError, TelegramBadRequest) as exc:
        log.warning("замена на %s: %s", cand["id"], exc)
        with contextlib.suppress(TelegramBadRequest):
            await cb.message.edit_reply_markup(reply_markup=alt_kb(row["id"]))
        with contextlib.suppress(Exception):
            note = await cb.message.reply("Этот вариант не загрузился, выберите другой.")
            if group:
                later(delete_later(bot, note.chat.id, note.message_id, 15))
        return
    ordered = [cand] + [c for j, c in enumerate(results) if j != i]
    await db.finish_search(row["id"], ordered, True)


# ---------- обязательная подписка ----------

@router.callback_query(F.data == "sub:check")
async def cb_sub_check(cb: CallbackQuery, bot: Bot, db: Database) -> None:
    need = await subs.missing(bot, db, cb.from_user.id, fresh=True)
    if need:
        return await cb.answer("Подписка найдена не на все каналы", show_alert=True)
    await cb.answer("Готово")
    if cb.message.chat.type == "private":
        with contextlib.suppress(TelegramBadRequest):
            await cb.message.edit_text("✅ Спасибо! Теперь напишите название трека.")
    else:
        with contextlib.suppress(TelegramBadRequest):
            await cb.message.delete()


@router.callback_query(F.data == "noop")
async def cb_noop(cb: CallbackQuery) -> None:
    await cb.answer("Трек загружается, подождите несколько секунд")
