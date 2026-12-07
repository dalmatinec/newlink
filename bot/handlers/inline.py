"""Инлайн-режим: человек пишет в любом чате «@бот название», выбирает трек, сообщение уходит с пометкой via @бот.

Треки из библиотеки отправляются сразу. Новый трек сначала приходит заглушкой «Загружаю», бот качает его,
загружает в служебный чат (чтобы получить file_id: в инлайн-сообщение файл напрямую загрузить нельзя)
и подменяет заглушку на аудио. Для этого в @BotFather нужно включить /setinline и /setinlinefeedback.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time

from aiogram import Bot, Router
from aiogram.exceptions import TelegramBadRequest
from aiogram.types import (ChosenInlineResult, InlineKeyboardButton, InlineKeyboardMarkup, InlineQuery,
                           InlineQueryResultArticle, InlineQueryResultCachedAudio, InlineQueryResultsButton,
                           InputMediaAudio, InputTextMessageContent)

from bot import subs
from bot.config import Config
from bot.db import Database
from bot.music import MusicError, fmt_duration
from bot.service import Finder

log = logging.getLogger(__name__)
router = Router(name="inline")

_last_inline: dict[int, float] = {}
WAIT_KB = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="⏳ Загружаю", callback_data="noop")]])


async def _answer(q: InlineQuery, results: list, button: InlineQueryResultsButton | None = None,
                  personal: bool = False, cache: int = 300) -> None:
    with contextlib.suppress(TelegramBadRequest):
        await q.answer(results, cache_time=cache, is_personal=personal, button=button)


@router.inline_query()
async def on_inline(q: InlineQuery, bot: Bot, db: Database, finder: Finder) -> None:
    uid = q.from_user.id
    row = await db.user(uid)
    if row and row["banned"]:
        return await _answer(q, [], personal=True, cache=30)
    if db.num("need_start") and (row is None or not row["started"] or row["blocked"]):
        return await _answer(q, [], InlineQueryResultsButton(text="▶️ Нажмите, чтобы начать", start_parameter="go"),
                             personal=True, cache=0)
    if await subs.missing(bot, db, uid):
        return await _answer(q, [], InlineQueryResultsButton(text="📢 Подпишитесь, чтобы искать",
                                                             start_parameter="subs"), personal=True, cache=0)
    text = " ".join(q.query.split())
    if len(text) < 3:
        return await _answer(q, [], cache=30)
    # Telegram присылает запрос почти на каждую букву: не чаще раза в 1,5 секунды на человека
    if time.time() - _last_inline.get(uid, 0) < 1.5:
        await asyncio.sleep(1.5)
    _last_inline[uid] = time.time()
    try:
        cands = await asyncio.wait_for(finder.candidates(text), 8)
    except (asyncio.TimeoutError, Exception) as exc:
        log.warning("инлайн %r: %s", text, exc)
        return await _answer(q, [], cache=5)
    results = []
    for c in cands[:8]:
        track = await db.track(c["id"])
        name = f"{c['performer']} - {c['title']}" if c["performer"] else c["title"]
        if track:
            results.append(InlineQueryResultCachedAudio(id=c["id"][:64], audio_file_id=track["file_id"]))
        else:
            results.append(InlineQueryResultArticle(
                id=c["id"][:64], title=name[:100], description=fmt_duration(c["duration"]),
                input_message_content=InputTextMessageContent(message_text=f"🎧 {name}"),
                reply_markup=WAIT_KB))
    await _answer(q, results)


@router.chosen_inline_result()
async def on_chosen(r: ChosenInlineResult, bot: Bot, db: Database, finder: Finder, config: Config) -> None:
    await db.add_search(r.from_user.id, 0, r.query)
    if not r.inline_message_id:
        return                                      # трек из библиотеки уже отправлен как есть
    cands = await finder.candidates(" ".join(r.query.split()))
    cand = next((c for c in cands if c["id"][:64] == r.result_id), None)
    try:
        if cand is None:
            raise MusicError("вариант устарел")
        file_id = await _file_id(bot, db, finder, cand, config.storage_chat)
        await bot.edit_message_media(
            inline_message_id=r.inline_message_id,
            media=InputMediaAudio(media=file_id, title=cand["title"], performer=cand["performer"] or None,
                                  duration=cand["duration"] or None))
    except (MusicError, TelegramBadRequest) as exc:
        log.warning("инлайн-загрузка %s: %s", r.result_id, exc)
        with contextlib.suppress(TelegramBadRequest):
            await bot.edit_message_text(inline_message_id=r.inline_message_id,
                                        text="Не получилось загрузить трек. Попробуйте другой вариант.")


async def _file_id(bot: Bot, db: Database, finder: Finder, cand: dict, storage_chat: int) -> str:
    row = await db.track(cand["id"])
    if row:
        return row["file_id"]
    prepared = await finder.prepare(cand)
    try:
        msg = await bot.send_audio(storage_chat, prepared.media, title=cand["title"],
                                   performer=cand["performer"] or None, duration=cand["duration"] or None,
                                   thumbnail=prepared.thumb, disable_notification=True)
    finally:
        prepared.done()
    with contextlib.suppress(TelegramBadRequest):
        await bot.delete_message(storage_chat, msg.message_id)   # file_id работает и после удаления
    await db.save_track(cand["id"], cand["title"], cand["performer"], cand["duration"], msg.audio.file_id)
    return msg.audio.file_id
