"""Чаты: белый список, триггеры поиска, обязательный старт в личке, /ban и /unban."""

from __future__ import annotations

import logging
import time

from aiogram import Bot, F, Router
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command, CommandObject
from aiogram.types import ChatMemberUpdated, InlineKeyboardButton, InlineKeyboardMarkup, Message

from bot import sender, subs, triggers
from bot.config import Config
from bot.db import Database
from bot.handlers.search import check_limits, delete_later, later, run_search
from bot.service import Finder

log = logging.getLogger(__name__)
router = Router(name="group")
router.message.filter(F.chat.type.in_({"group", "supergroup"}))
router.my_chat_member.filter(F.chat.type.in_({"group", "supergroup"}))

ANON_ADMIN_ID = 1087968824
_gate_shown: dict[int, float] = {}    # кому недавно показывали «нажмите старт», чтобы не спамить


async def _say(message: Message, text: str, **kw) -> Message:
    return await sender.to_group(lambda: message.reply(text, parse_mode="HTML", **kw))


# ---------- белый список ----------

@router.my_chat_member()
async def on_added(event: ChatMemberUpdated, bot: Bot, db: Database, config: Config) -> None:
    was = event.old_chat_member.status
    now = event.new_chat_member.status
    if now in ("left", "kicked") or was not in ("left", "kicked"):
        return
    title = event.chat.title or ""
    if event.from_user and event.from_user.id in config.owner_ids:
        await db.save_chat(event.chat.id, title, allowed=True)
        await sender.to_group(lambda: bot.send_message(
            event.chat.id, "✅ Бот подключён. Чтобы найти музыку, напишите: <b>трек</b> и название.",
            parse_mode="HTML"))
        return
    if await db.is_allowed(event.chat.id):
        return
    await db.save_chat(event.chat.id, title, allowed=False)
    log.info("добавили в чужой чат %s (%s), выхожу", event.chat.id, title)
    try:
        await bot.send_message(event.chat.id, "Этот бот работает только в разрешённых чатах.")
        await bot.leave_chat(event.chat.id)
    except TelegramBadRequest:
        pass


@router.message(F.migrate_to_chat_id)
async def on_migrate(message: Message, db: Database) -> None:
    await db.move_chat(message.chat.id, message.migrate_to_chat_id)


@router.message(Command("allow", "deny"))
async def cmd_allow(message: Message, command: CommandObject, db: Database, config: Config, bot: Bot) -> None:
    if not message.from_user or message.from_user.id not in config.owner_ids:
        return
    allow = command.command == "allow"
    await db.save_chat(message.chat.id, message.chat.title or "", allowed=allow)
    if allow:
        await _say(message, "✅ Чат разрешён.")
    else:
        await _say(message, "Чат отключён, выхожу.")
        await bot.leave_chat(message.chat.id)


# ---------- бан ----------

async def _is_admin(bot: Bot, message: Message, config: Config) -> bool:
    if message.sender_chat and message.sender_chat.id == message.chat.id:
        return True
    user = message.from_user
    if not user:
        return False
    if user.id in config.owner_ids or user.id == ANON_ADMIN_ID:
        return True
    try:
        member = await bot.get_chat_member(message.chat.id, user.id)
    except TelegramBadRequest:
        return False
    return member.status in ("creator", "administrator")


@router.message(Command("ban", "unban"))
async def cmd_ban(message: Message, command: CommandObject, bot: Bot, db: Database, config: Config) -> None:
    if not await db.is_allowed(message.chat.id):
        return
    if not await _is_admin(bot, message, config):
        return await _say(message, "Эта команда доступна только администраторам группы.")
    target = None
    reply = message.reply_to_message
    if reply:
        row = await db.search_by_msg(message.chat.id, reply.message_id)
        if row:
            target = row["user_id"]                 # реплай на трек от бота: банится тот, кто искал
        elif reply.from_user and not reply.from_user.is_bot:
            target = reply.from_user.id
    elif (command.args or "").strip().isdigit():
        target = int(command.args.strip())
    if target is None:
        return await _say(message, f"Отправьте /{command.command} ответом на сообщение человека или на его трек, "
                                   f"или укажите ID: <code>/{command.command} 123456789</code>")
    ban = command.command == "ban"
    await db.set_banned(target, ban)
    await _say(message, f"🚫 Пользователь <code>{target}</code> больше не может искать музыку." if ban
               else f"✅ Пользователь <code>{target}</code> снова может искать музыку.")


# ---------- поиск ----------

@router.message(F.text)
async def on_text(message: Message, bot: Bot, db: Database, finder: Finder, config: Config) -> None:
    user = message.from_user
    if not user or user.is_bot or message.sender_chat:
        return
    reply = message.reply_to_message
    reply_to_other = bool(reply and reply.from_user and reply.from_user.id not in (user.id, bot.id))
    me = await bot.me()
    trig = triggers.parse(message.text, me.username or "", reply_to_other)
    if trig is None or not await db.is_allowed(message.chat.id):
        return
    row = await db.user(user.id)
    if row and row["banned"]:
        return
    if db.num("need_start") and (row is None or not row["started"] or row["blocked"]):
        return await _gate(message, bot, me.username or "")
    await db.touch_user(user.id, user.username or "", user.full_name)
    if db.num("sub_groups"):
        need = await subs.missing(bot, db, user.id)
        if need:
            if time.time() - _gate_shown.get(user.id, 0) >= 60:
                _gate_shown[user.id] = time.time()
                note = await _say(message, subs.TEXT, reply_markup=subs.keyboard(need))
                later(delete_later(bot, note.chat.id, note.message_id, 60))
            return
    refusal = await check_limits(message, db, group=True)
    if refusal:
        if trig.strict:
            note = await _say(message, refusal)
            later(delete_later(bot, note.chat.id, note.message_id, 10))
        return
    await run_search(message, trig.query, trig.strict, bot, db, finder, config.owner_ids)


async def _gate(message: Message, bot: Bot, username: str) -> None:
    uid = message.from_user.id
    if time.time() - _gate_shown.get(uid, 0) < 60:
        return
    _gate_shown[uid] = time.time()
    kb = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(
        text="▶️ Нажать старт", url=f"https://t.me/{username}?start=go")]])
    note = await _say(message, "Чтобы искать музыку, нажмите старт в личке бота. Потом повторите запрос.",
                      reply_markup=kb)
    later(delete_later(bot, note.chat.id, note.message_id, 30))
