"""Запуск: python -m bot"""

from __future__ import annotations

import asyncio
import logging
import os
import shutil

from aiogram import Bot, Dispatcher
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.exceptions import TelegramBadRequest, TelegramNetworkError, TelegramServerError, TelegramUnauthorizedError
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import (BotCommand, BotCommandScopeAllGroupChats, BotCommandScopeAllPrivateChats,
                           BotCommandScopeChat)

from bot.broadcast import Broadcast
from bot.config import Config
from bot.db import Database
from bot.handlers import build_router
from bot.music import Music
from bot.service import Finder

log = logging.getLogger("bot")


def build_dispatcher(config: Config, db: Database, music: Music) -> Dispatcher:
    dp = Dispatcher(storage=MemoryStorage())
    dp.include_router(build_router(config.owner_ids))
    dp["db"] = db
    dp["config"] = config
    dp["finder"] = Finder(db, music)
    dp["broadcast"] = Broadcast(config.broadcast_rate)
    return dp


async def set_commands(bot: Bot, config: Config) -> None:
    await bot.set_my_commands([BotCommand(command="start", description="Начать")],
                              scope=BotCommandScopeAllPrivateChats())
    await bot.set_my_commands([
        BotCommand(command="ban", description="Запретить человеку поиск"),
        BotCommand(command="unban", description="Разрешить поиск снова"),
    ], scope=BotCommandScopeAllGroupChats())
    for owner in config.owner_ids:
        try:
            await bot.set_my_commands([BotCommand(command="admin", description="Панель управления"),
                                       BotCommand(command="start", description="Начать")],
                                      scope=BotCommandScopeChat(chat_id=owner))
        except TelegramBadRequest:
            pass


async def wait_for_telegram(bot: Bot):
    delay = 5
    while True:
        try:
            return await bot.get_me()
        except TelegramUnauthorizedError:
            raise SystemExit("Telegram не принял токен: проверьте BOT_TOKEN в .env") from None
        except (TelegramNetworkError, TelegramServerError, OSError, asyncio.TimeoutError) as exc:
            log.warning("нет связи с Telegram: %s, повтор через %s сек", exc, delay)
            await asyncio.sleep(delay)
            delay = min(delay * 2, 60)


async def main() -> None:
    logging.basicConfig(level=os.environ.get("LOG_LEVEL", "INFO"),
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    config = Config.from_env()
    if not shutil.which("ffmpeg"):
        raise SystemExit("Не найден ffmpeg: apt install ffmpeg")
    tmp = os.path.join(config.data_dir, "tmp")
    for name in os.listdir(tmp):                     # недокачанное с прошлого запуска
        try:
            os.remove(os.path.join(tmp, name))
        except OSError:
            pass
    db = Database(config.db_path)
    await db.connect()
    music = Music(tmp, config.cookies, config.max_minutes, config.downloads)
    bot = Bot(config.bot_token, session=AiohttpSession(proxy=config.proxy, timeout=180))
    dp = build_dispatcher(config, db, music)
    try:
        me = await wait_for_telegram(bot)
        log.info("бот @%s запущен, куки YouTube: %s", me.username, "есть" if music.has_cookies() else "нет")
        try:
            await set_commands(bot, config)
        except (TelegramNetworkError, TelegramServerError) as exc:
            log.warning("меню команд не обновлено: %s", exc)
        await dp.start_polling(bot, allowed_updates=dp.resolve_used_update_types())
    finally:
        await db.close()
        await bot.session.close()


if __name__ == "__main__":
    asyncio.run(main())
