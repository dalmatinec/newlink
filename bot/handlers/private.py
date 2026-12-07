"""Личка: /start и поиск любым текстом."""

from __future__ import annotations

from aiogram import Bot, F, Router
from aiogram.filters import ChatMemberUpdatedFilter, CommandObject, CommandStart, KICKED, MEMBER
from aiogram.types import ChatMemberUpdated, Message

from bot import subs, triggers
from bot.config import Config
from bot.db import Database
from bot.handlers.search import check_limits, run_search
from bot.service import Finder

router = Router(name="private")
router.message.filter(F.chat.type == "private")
router.my_chat_member.filter(F.chat.type == "private")


@router.my_chat_member(ChatMemberUpdatedFilter(member_status_changed=KICKED))
async def on_block(event: ChatMemberUpdated, db: Database) -> None:
    await db.set_blocked(event.from_user.id, True)


@router.my_chat_member(ChatMemberUpdatedFilter(member_status_changed=MEMBER))
async def on_unblock(event: ChatMemberUpdated, db: Database) -> None:
    await db.set_blocked(event.from_user.id, False)


@router.message(CommandStart())
async def cmd_start(message: Message, command: CommandObject, bot: Bot, db: Database, config: Config) -> None:
    u = message.from_user
    await db.touch_user(u.id, u.username or "", u.full_name, started=True)
    text = db.get("welcome") or "🎧 Напишите название трека."
    if command.args == "go":
        text = "✅ Готово, теперь можно искать музыку в чате.\n\n" + text
    if u.id in config.owner_ids:
        text += "\n\nПанель управления: /admin"
    await message.answer(text, parse_mode="HTML")
    need = await subs.missing(bot, db, u.id)
    if need:
        await message.answer(subs.TEXT, reply_markup=subs.keyboard(need))


@router.message(F.text & ~F.text.startswith("/"))
async def on_text(message: Message, bot: Bot, db: Database, finder: Finder, config: Config) -> None:
    u = message.from_user
    row = await db.touch_user(u.id, u.username or "", u.full_name, started=True)
    if row["banned"]:
        return
    trig = triggers.parse(message.text)            # «трек асха» в личке тоже понимаем
    query = trig.query if trig else " ".join(message.text.split())
    if not 2 <= len(query) <= 100:
        return await message.answer("Напишите название трека или исполнителя.")
    need = await subs.missing(bot, db, u.id)
    if need:
        return await message.answer(subs.TEXT, reply_markup=subs.keyboard(need))
    refusal = await check_limits(message, db, group=False)
    if refusal:
        return await message.answer(refusal)
    await run_search(message, query, True, bot, db, finder, config.owner_ids)
