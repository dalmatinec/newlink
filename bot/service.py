"""Найти варианты и отдать трек в Telegram, используя библиотеку уже загруженных файлов."""

from __future__ import annotations

import logging
from dataclasses import dataclass

from aiogram import Bot
from aiogram.exceptions import TelegramBadRequest
from aiogram.types import FSInputFile, InlineKeyboardMarkup, InputMediaAudio, Message

from bot import sender
from bot.db import Database
from bot.music import Music, MusicError, cleanup
from bot.triggers import normalize

log = logging.getLogger(__name__)
TRIES = 3   # если вариант не скачался, пробуем следующий


@dataclass
class Prepared:
    media: str | FSInputFile
    thumb: FSInputFile | None
    cand: dict
    path: str | None = None       # временный файл, удалить после отправки

    def done(self) -> None:
        if self.path:
            cleanup(self.path)


class Finder:
    def __init__(self, db: Database, music: Music) -> None:
        self.db = db
        self.music = music

    async def candidates(self, query: str) -> list[dict]:
        key = normalize(query)
        cached = await self.db.cached_query(key)
        if cached:
            return cached
        found = await self.music.search(query)
        if found:
            await self.db.save_query(key, found)
        return found

    async def prepare(self, cand: dict) -> Prepared:
        """Файл из библиотеки, а если его там нет — скачать."""
        row = await self.db.track(cand["id"])
        if row:
            await self.db.hit(cand["id"])
            return Prepared(row["file_id"], None, cand)
        dl = await self.music.download(cand)
        return Prepared(FSInputFile(dl.path), FSInputFile(dl.thumb) if dl.thumb else None, cand, dl.path)

    async def _remember(self, prepared: Prepared, msg: Message | bool) -> None:
        if isinstance(msg, Message) and msg.audio and prepared.path:
            c = prepared.cand
            await self.db.save_track(c["id"], c["title"], c["performer"], c["duration"], msg.audio.file_id)

    async def send(self, bot: Bot, chat_id: int, cands: list[dict], reply_to: int | None,
                   markup: InlineKeyboardMarkup | None, group: bool, query: str = "") -> tuple[Message, dict]:
        """Отправляет первый вариант, который удалось получить. Возвращает (сообщение, вариант).
        Если YouTube не даёт скачать, сам переходит на SoundCloud."""
        try:
            return await self._send_first(bot, chat_id, cands, reply_to, markup, group)
        except MusicError:
            # YouTube не отдал ни один вариант: пробуем SoundCloud, какой бы ни была причина
            if not (query and any(c["id"].startswith("yt:") for c in cands[:TRIES])):
                raise
        sc = await self.music.search_soundcloud(query)
        if not sc:
            raise MusicError("на SoundCloud тоже ничего")
        await self.db.save_query(normalize(query), sc)
        return await self._send_first(bot, chat_id, sc, reply_to, markup, group)

    async def _send_first(self, bot: Bot, chat_id: int, cands: list[dict], reply_to: int | None,
                          markup: InlineKeyboardMarkup | None, group: bool) -> tuple[Message, dict]:
        last_error: Exception | None = None
        for cand in cands[:TRIES]:
            if cand["id"].startswith("yt:") and self.music.youtube_blocked() and not await self.db.track(cand["id"]):
                last_error = MusicError("YouTube требует вход")
                continue
            try:
                prepared = await self.prepare(cand)
            except MusicError as exc:
                log.warning("не скачался %s: %s", cand["id"], exc)
                last_error = exc
                continue
            try:
                async def call():
                    return await bot.send_audio(
                        chat_id, prepared.media, title=cand["title"], performer=cand["performer"] or None,
                        duration=cand["duration"] or None, thumbnail=prepared.thumb, reply_markup=markup,
                        reply_to_message_id=reply_to, allow_sending_without_reply=True)
                msg = await (sender.to_group(call) if group else sender.retry(call))
            except TelegramBadRequest as exc:
                if isinstance(prepared.media, str):   # file_id перестал работать: забываем и качаем заново
                    await self.db.drop_track(cand["id"])
                log.warning("не отправился %s: %s", cand["id"], exc)
                last_error = exc
                continue
            finally:
                prepared.done()
            await self._remember(prepared, msg)
            return msg, cand
        raise MusicError(str(last_error) if last_error else "нет вариантов")

    async def replace(self, bot: Bot, chat_id: int, message_id: int, cand: dict,
                      markup: InlineKeyboardMarkup | None, group: bool) -> None:
        """Кнопка «Не то»: меняет файл в том же сообщении."""
        prepared = await self.prepare(cand)
        try:
            media = InputMediaAudio(media=prepared.media, title=cand["title"], performer=cand["performer"] or None,
                                    duration=cand["duration"] or None, thumbnail=prepared.thumb)

            async def call():
                return await bot.edit_message_media(media=media, chat_id=chat_id, message_id=message_id,
                                                    reply_markup=markup)
            msg = await (sender.to_group(call) if group else sender.retry(call))
        finally:
            prepared.done()
        await self._remember(prepared, msg)
