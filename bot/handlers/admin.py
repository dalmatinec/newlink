"""Панель управления владельца: /admin в личке с ботом."""

from __future__ import annotations

import contextlib
import os
import re

from aiogram import Bot, F, Router
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command, StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

from bot import posts
from bot.broadcast import Broadcast
from bot.db import DEFAULT_WELCOME, Database
from bot.music import MusicError, cleanup, deno_path
from bot.service import Finder

router = Router(name="admin")


class A(StatesGroup):
    fwd = State()        # ждём пост, который перешлём как есть
    post = State()       # конструктор: текст/медиа
    buttons = State()    # конструктор: кнопки
    welcome = State()
    sub_add = State()
    cookies = State()


def kb(rows: list[list[tuple]]) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text=b[0], callback_data=b[1], style=b[2] if len(b) > 2 else None)
        for b in row] for row in rows])


BACK = ("⬅️ Меню", "a:menu")
CANCEL = [[("Отмена", "a:menu")]]


async def show(target: Message | CallbackQuery, text: str, markup: InlineKeyboardMarkup | None = None) -> None:
    if isinstance(target, CallbackQuery):
        try:
            await target.answer()
        except TelegramBadRequest:
            pass   # уже ответили на нажатие раньше
        try:
            await target.message.edit_text(text, parse_mode="HTML", reply_markup=markup,
                                           link_preview_options={"is_disabled": True})
            return
        except TelegramBadRequest as exc:
            if "not modified" in str(exc):
                return
        await target.message.answer(text, parse_mode="HTML", reply_markup=markup)
    else:
        await target.answer(text, parse_mode="HTML", reply_markup=markup,
                            link_preview_options={"is_disabled": True})


def esc(text: str) -> str:
    return (text or "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


# ---------- главное меню ----------

async def menu(target, db: Database, bc: Broadcast) -> None:
    s = await db.stats()
    text = (f"🎧 <b>Панель управления</b>\n\n"
            f"Чатов: {s['chats']}, пользователей: <b>{s['users']}</b>\n"
            f"Поисков за сутки: <b>{s['day']}</b>, найдено {s['day_found']}\n"
            f"Треков в библиотеке: {s['tracks']}")
    if bc.running:
        text += "\n\n📣 Идёт рассылка\n" + bc.progress()
    await show(target, text, kb([
        [("💬 Чаты", "a:chats"), ("📊 Топ", "a:top")],
        [("⚙️ Лимиты", "a:limits"), ("👋 Приветствие", "a:welcome")],
        [("📣 Рассылка", "a:bc"), ("📢 Подписка", "a:subs")],
        [("🍪 Куки YouTube", "a:ck"), ("🚫 Бан", "a:bans")],
        [("🔄", "a:menu")],
    ]))


@router.message(Command("admin"))
async def cmd_admin(message: Message, state: FSMContext, db: Database, broadcast: Broadcast) -> None:
    await state.clear()
    await menu(message, db, broadcast)


@router.callback_query(F.data == "a:menu")
async def cb_menu(cb: CallbackQuery, state: FSMContext, db: Database, broadcast: Broadcast) -> None:
    await state.clear()
    await menu(cb, db, broadcast)


# ---------- рассылка ----------

@router.callback_query(F.data == "a:bc")
async def cb_bc(cb: CallbackQuery, state: FSMContext, db: Database, broadcast: Broadcast) -> None:
    await state.clear()
    if broadcast.running:
        return await show(cb, "📣 <b>Идёт рассылка</b>\n\n" + broadcast.progress(),
                          kb([[("⏹ Остановить", "a:bc:stop", "danger")], [("🔄 Обновить", "a:bc"), BACK]]))
    n = len(await db.audience())
    await show(cb, f"📣 <b>Рассылка</b>\n\nПолучателей: <b>{n}</b>\n\n"
                   f"↪️ <b>Переслать готовый пост.</b> Бот перешлёт пост без изменений, вместе с кнопками "
                   f"и премиум-эмодзи. Подходит для постов из каналов.\n\n"
                   f"🛠 <b>Собрать пост.</b> Пост от имени бота: текст или медиа, премиум-эмодзи, "
                   f"цветные кнопки со значками.",
               kb([[("↪️ Переслать готовый", "a:bc:fwd"), ("🛠 Собрать пост", "a:bc:new")], [BACK]]))


@router.callback_query(F.data == "a:bc:stop")
async def cb_bc_stop(cb: CallbackQuery, state: FSMContext, db: Database, broadcast: Broadcast) -> None:
    broadcast.stop = True
    await cb.answer("Рассылка останавливается")
    await menu(cb, db, broadcast)


@router.callback_query(F.data == "a:bc:fwd")
async def cb_bc_fwd(cb: CallbackQuery, state: FSMContext) -> None:
    await state.set_state(A.fwd)
    await show(cb, "↪️ Перешлите сюда пост, который нужно разослать.\n\n"
                   "Не удаляйте его, пока идёт рассылка. Если пост ваш собственный, используйте сборку поста, "
                   "иначе получатели увидят ваше имя в пересылке.",
               kb(CANCEL))


@router.message(A.fwd)
async def on_bc_fwd(message: Message, state: FSMContext, db: Database) -> None:
    await state.update_data(job={"mode": "forward", "chat_id": message.chat.id, "message_id": message.message_id})
    n = len(await db.audience())
    await message.reply(f"Отправить этот пост? Получателей: <b>{n}</b>", parse_mode="HTML",
                        reply_markup=kb([[(f"✅ Отправить ({n})", "a:bc:go", "success")], CANCEL[0]]))


@router.callback_query(F.data == "a:bc:new")
async def cb_bc_new(cb: CallbackQuery, state: FSMContext) -> None:
    await state.set_state(A.post)
    await state.update_data(post=None)
    await show(cb, "🛠 <b>Шаг 1 из 2. Пост</b>\n\nОтправьте текст, фото, видео или GIF с подписью. "
                   "Форматирование, ссылки и премиум-эмодзи сохранятся.", kb(CANCEL))


@router.message(A.post)
async def on_bc_post(message: Message, state: FSMContext, bot: Bot, db: Database) -> None:
    post = posts.extract(message)
    if isinstance(post, str):
        return await message.answer(post)
    old = (await state.get_data()).get("post")
    if old:   # меняли только текст/медиа: кнопки оставляем
        post["buttons"] = old["buttons"]
        await state.update_data(post=post)
        return await _preview(message, state, bot, db)
    await state.update_data(post=post)
    await state.set_state(A.buttons)
    await message.answer("🔘 <b>Шаг 2 из 2. Кнопки</b>\n\n" + posts.BUTTONS_HINT, parse_mode="HTML",
                         reply_markup=kb([[("Без кнопок", "a:bc:nobtn")], CANCEL[0]]),
                         link_preview_options={"is_disabled": True})


@router.message(A.buttons, F.text)
async def on_bc_buttons(message: Message, state: FSMContext, bot: Bot, db: Database) -> None:
    if message.text.strip() == "-":
        rows = []
    else:
        rows, errors = posts.parse_buttons(message)
        if errors or not rows:
            return await message.answer("Ошибка в кнопках:\n" + "\n".join(esc(e) for e in errors[:5]) +
                                        "\n\n" + posts.BUTTONS_HINT, parse_mode="HTML",
                                        link_preview_options={"is_disabled": True})
    data = await state.get_data()
    data["post"]["buttons"] = rows
    await state.update_data(post=data["post"])
    await _preview(message, state, bot, db)


@router.callback_query(A.buttons, F.data == "a:bc:nobtn")
async def cb_bc_nobtn(cb: CallbackQuery, state: FSMContext, bot: Bot, db: Database) -> None:
    await cb.answer()
    data = await state.get_data()
    data["post"]["buttons"] = []
    await state.update_data(post=data["post"])
    await _preview(cb.message, state, bot, db)


async def _preview(message: Message, state: FSMContext, bot: Bot, db: Database) -> None:
    post = (await state.get_data())["post"]
    await state.set_state(None)
    try:
        await posts.send(bot, message.chat.id, post)
    except TelegramBadRequest as exc:
        await state.set_state(A.buttons)
        return await message.answer(f"Telegram не принял пост: {esc(exc.message)}\n\nОтправьте кнопки ещё раз "
                                    f"или нажмите Отмена.", parse_mode="HTML", reply_markup=kb(CANCEL))
    await state.update_data(job={"mode": "post", "post": post})
    n = len(await db.audience())
    await message.answer(f"👆 Так пост увидят получатели. Отправить? Получателей: <b>{n}</b>",
                         parse_mode="HTML", reply_markup=kb([
                             [(f"✅ Отправить ({n})", "a:bc:go", "success")],
                             [("📝 Изменить пост", "a:bc:edpost"), ("🔘 Изменить кнопки", "a:bc:edbtn")],
                             CANCEL[0]]))


@router.callback_query(F.data == "a:bc:edpost")
async def cb_bc_edpost(cb: CallbackQuery, state: FSMContext) -> None:
    if not (await state.get_data()).get("post"):
        return await cb.answer("Черновик не найден. Начните заново", show_alert=True)
    await state.set_state(A.post)
    await show(cb, "📝 Отправьте новый текст или медиа. Кнопки останутся без изменений.", kb(CANCEL))


@router.callback_query(F.data == "a:bc:edbtn")
async def cb_bc_edbtn(cb: CallbackQuery, state: FSMContext) -> None:
    post = (await state.get_data()).get("post")
    if not post:
        return await cb.answer("Черновик не найден. Начните заново", show_alert=True)
    await state.set_state(A.buttons)
    current = posts.buttons_text(post["buttons"])
    await show(cb, "🔘 <b>Кнопки</b>\n\n" +
               (f"Сейчас:\n<code>{esc(current)}</code>\n\n" if current else "Сейчас кнопок нет.\n\n") +
               posts.BUTTONS_HINT + "\n\nОтправьте новые кнопки или <code>-</code>, чтобы убрать все.",
               kb([[("Без кнопок", "a:bc:nobtn")], CANCEL[0]]))


@router.callback_query(F.data == "a:bc:go")
async def cb_bc_go(cb: CallbackQuery, state: FSMContext, bot: Bot, db: Database, broadcast: Broadcast) -> None:
    job = (await state.get_data()).get("job")
    await state.clear()
    if not job:
        return await cb.answer("Черновик не найден. Начните заново", show_alert=True)
    if not broadcast.start(bot, db, job, cb.message.chat.id):
        return await cb.answer("Уже идёт другая рассылка", show_alert=True)
    await cb.answer("Рассылка запущена")
    try:
        await cb.message.edit_reply_markup(reply_markup=None)
    except TelegramBadRequest:
        pass


# ---------- приветствие ----------

async def welcome_screen(target, state: FSMContext, db: Database, note: str = "") -> None:
    await state.set_state(A.welcome)
    cur = db.get("welcome")
    body = f"<blockquote>{cur}</blockquote>" if cur else "<i>Выключено</i>"
    rows = [[("↩️ Стандартное", "a:welcome:def"), ("🔕 Выключить", "a:welcome:off")]] if cur \
        else [[("↩️ Включить стандартное", "a:welcome:def")]]
    await show(target, f"{note}👋 <b>Приветствие</b>\n\n{body}\n\nОтправьте новый текст, чтобы заменить.",
               kb(rows + [[BACK]]))


@router.callback_query(F.data == "a:welcome")
async def cb_welcome(cb: CallbackQuery, state: FSMContext, db: Database) -> None:
    await welcome_screen(cb, state, db)


@router.callback_query(F.data.in_({"a:welcome:def", "a:welcome:off"}))
async def cb_welcome_set(cb: CallbackQuery, state: FSMContext, db: Database) -> None:
    await db.set("welcome", DEFAULT_WELCOME if cb.data.endswith("def") else "")
    await welcome_screen(cb, state, db)


@router.message(A.welcome, F.text)
async def on_welcome(message: Message, state: FSMContext, db: Database) -> None:
    await db.set("welcome", message.html_text)
    await welcome_screen(message, state, db, "✅ Сохранено\n\n")


# ---------- чаты ----------

@router.callback_query(F.data == "a:chats")
async def cb_chats(cb: CallbackQuery, db: Database) -> None:
    rows = await db.chats()
    buttons = [[((("✅ " if c["allowed"] else "⛔ ") + (c["title"] or str(c["id"])))[:40], f"a:chat:{c['id']}"),
                ("🚪", f"a:leave:{c['id']}")] for c in rows[:30]]
    text = ("💬 <b>Чаты</b>\n\nБот работает только в чатах с ✅. Нажмите на чат, чтобы включить или выключить, "
            "🚪 чтобы бот вышел.\n\nЧтобы подключить новый чат, добавьте в него бота со своего аккаунта.")
    await show(cb, text, kb(buttons + [[BACK]]))


@router.callback_query(F.data.startswith("a:chat:"))
async def cb_chat_toggle(cb: CallbackQuery, db: Database) -> None:
    chat_id = int(cb.data.split(":")[2])
    row = await db.chat(chat_id)
    if row:
        await db.save_chat(chat_id, row["title"], allowed=not row["allowed"])
    await cb_chats(cb, db)


@router.callback_query(F.data.startswith("a:leave:"))
async def cb_leave(cb: CallbackQuery, bot: Bot, db: Database) -> None:
    chat_id = int(cb.data.split(":")[2])
    try:
        await bot.leave_chat(chat_id)
    except TelegramBadRequest:
        pass
    await db.forget_chat(chat_id)
    await cb_chats(cb, db)


# ---------- лимиты ----------

COOLDOWNS = [5, 10, 12, 20, 30, 60]
HOURLY = [10, 20, 30, 50, 100, 300]


def _next(values: list[int], cur: int) -> int:
    return next((v for v in values if v > cur), values[0])


@router.callback_query(F.data == "a:limits")
async def cb_limits(cb: CallbackQuery, db: Database) -> None:
    need = db.num("need_start")
    text = ("⚙️ <b>Лимиты</b>\n\n"
            f"Пауза между поисками одного человека: <b>{db.num('cooldown')} сек</b>\n"
            f"Поисков в час на человека: <b>{db.num('hourly')}</b>\n"
            f"Старт в личке перед поиском в чате: <b>{'обязателен' if need else 'не нужен'}</b>")
    await show(cb, text, kb([
        [(f"⏱ {db.num('cooldown')} сек", "a:lim:cooldown"), (f"🔢 {db.num('hourly')} в час", "a:lim:hourly")],
        [(f"▶️ Старт: {'да' if need else 'нет'}", "a:lim:need_start")],
        [BACK],
    ]))


@router.callback_query(F.data.startswith("a:lim:"))
async def cb_limit_set(cb: CallbackQuery, db: Database) -> None:
    key = cb.data.split(":")[2]
    if key == "cooldown":
        await db.set(key, str(_next(COOLDOWNS, db.num(key))))
    elif key == "hourly":
        await db.set(key, str(_next(HOURLY, db.num(key))))
    elif key == "need_start":
        await db.set(key, "0" if db.num(key) else "1")
    await cb_limits(cb, db)


# ---------- топ ----------

@router.callback_query(F.data == "a:top")
async def cb_top(cb: CallbackQuery, db: Database) -> None:
    queries = await db.top_queries()
    users = await db.top_users()
    lines = ["📊 <b>Топ запросов за неделю</b>"]
    lines += [f"{n}. {esc(q['query'])} ({q['n']})" for n, q in enumerate(queries, 1)] or ["Пока пусто"]
    lines += ["", "👥 <b>Кто больше всех ищет</b>"]
    lines += [f"{n}. {esc(('@' + u['username']) if u['username'] else u['name'] or str(u['id']))} ({u['searches']})"
              for n, u in enumerate(users, 1)] or ["Пока пусто"]
    await show(cb, "\n".join(lines), kb([[BACK]]))


# ---------- обязательная подписка ----------

async def subs_screen(target, db: Database, note: str = "") -> None:
    on, groups = db.num("sub_on"), db.num("sub_groups")
    rows = await db.subs()
    lines = [f"{note}📢 <b>Обязательная подписка</b>", "",
             f"Статус: <b>{'включена' if on else 'выключена'}</b>",
             f"Где проверять: <b>{'в личке и в чатах' if groups else 'только в личке'}</b>", ""]
    lines += [f"• {esc(r['title'] or str(r['chat_id']))}" + ("" if r["checked"] else " (без проверки)")
              for r in rows] or ["Каналов пока нет."]
    lines += ["", "Где бот админ, подписка проверяется. Ссылки без проверки человек видит один раз, "
                  "до нажатия Проверить."]
    buttons = [[("🔴 Выключить" if on else "🟢 Включить", "a:sub:on"),
                (f"💬 В чатах: {'да' if groups else 'нет'}", "a:sub:groups")]]
    buttons += [[(f"❌ {r['title'] or r['chat_id']}"[:40], f"a:sub:del:{r['chat_id']}")] for r in rows]
    buttons += [[("➕ Добавить канал", "a:sub:add")], [BACK]]
    await show(target, "\n".join(lines), kb(buttons))


@router.callback_query(F.data == "a:subs")
async def cb_subs(cb: CallbackQuery, state: FSMContext, db: Database) -> None:
    await state.clear()
    await subs_screen(cb, db)


@router.callback_query(F.data.in_({"a:sub:on", "a:sub:groups"}))
async def cb_sub_toggle(cb: CallbackQuery, db: Database) -> None:
    key = "sub_on" if cb.data.endswith(":on") else "sub_groups"
    if key == "sub_on" and not db.num(key) and not await db.subs():
        return await cb.answer("Сначала добавьте хотя бы один канал", show_alert=True)
    await db.set(key, "0" if db.num(key) else "1")
    await subs_screen(cb, db)


@router.callback_query(F.data.startswith("a:sub:del:"))
async def cb_sub_del(cb: CallbackQuery, db: Database) -> None:
    await db.del_sub(int(cb.data.split(":")[3]))
    if not await db.subs():
        await db.set("sub_on", "0")
    await subs_screen(cb, db)


@router.callback_query(F.data == "a:sub:add")
async def cb_sub_add(cb: CallbackQuery, state: FSMContext) -> None:
    await state.set_state(A.sub_add)
    await show(cb, "➕ Отправьте ссылку на канал или чат. Можно с названием для кнопки:\n"
                   "<code>Канал клиента - https://t.me/channel</code>\n\n"
                   "Если бот админ в канале, подписка будет проверяться. Для своего канала можно просто переслать "
                   "сюда любой пост из него.", kb([[("Отмена", "a:subs")]]))


def _parse_link(text: str) -> tuple[str, str]:
    """(название, ссылка) из «Название - ссылка», «@name» или «t.me/...»."""
    text = text.strip()
    m = re.match(r"^(.+?)\s+[-—–]\s+(\S+)$", text)
    title, link = (m.group(1).strip(), m.group(2)) if m else ("", text)
    if link.startswith("@"):
        link = "https://t.me/" + link[1:]
    elif link.startswith("t.me/"):
        link = "https://" + link
    return title, link


async def _checkable(bot: Bot, ref: int | str):
    """Чат, если бот в нём админ и может проверять подписку, иначе None."""
    try:
        chat = await bot.get_chat(ref)
        me = await bot.get_chat_member(chat.id, bot.id)
    except TelegramBadRequest:
        return None
    return chat if me.status in ("administrator", "creator") else None


@router.message(A.sub_add)
async def on_sub_add(message: Message, state: FSMContext, bot: Bot, db: Database) -> None:
    origin = message.forward_origin
    if origin is not None and getattr(origin, "chat", None):
        chat = await _checkable(bot, origin.chat.id)
        if chat is None:
            if not origin.chat.username:
                return await message.answer("Бот не админ в этом канале. Назначьте его админом или отправьте ссылку.")
            await db.add_sub(None, origin.chat.title or origin.chat.username,
                             f"https://t.me/{origin.chat.username}", checked=False)
            await state.clear()
            return await subs_screen(message, db, "✅ Добавлен без проверки (бот не админ)\n\n")
        title, link = chat.title or "", ""
    else:
        if not message.text:
            return await message.answer("Отправьте ссылку на канал или перешлите пост из него.")
        title, link = _parse_link(message.text)
        if not re.match(r"^https?://t\.me/\S+$", link):
            return await message.answer("Это не похоже на ссылку Telegram. Пример: https://t.me/channel")
        name = link.split("t.me/", 1)[1].split("/")[0]
        chat = None if name.startswith("+") or name == "joinchat" else await _checkable(bot, "@" + name)
        if chat is None:
            await db.add_sub(None, title or name.lstrip("+") or "Канал", link, checked=False)
            await state.clear()
            return await subs_screen(message, db, "✅ Добавлено без проверки\n\n")
        title = title or chat.title or ""
    if chat.username:
        link = f"https://t.me/{chat.username}"
    elif not link or "/+" not in link:
        try:
            link = (await bot.create_chat_invite_link(chat.id, name="Обязательная подписка")).invite_link
        except TelegramBadRequest:
            return await message.answer("Канал закрытый, а у бота нет права приглашать. Дайте это право и повторите.")
    await db.add_sub(chat.id, title or str(chat.id), link, checked=True)
    await state.clear()
    await subs_screen(message, db, "✅ Канал добавлен, подписка проверяется\n\n")


# ---------- куки YouTube ----------

COOKIES_HELP = (
    "Куки нужны, когда YouTube не отдаёт треки серверу и просит войти. Берите только <b>запасной</b> аккаунт Google.\n\n"
    "<b>С телефона (Android):</b>\n"
    "1. Установите Firefox и в меню Расширения добавьте <b>Get cookies.txt LOCALLY</b>. "
    "В настройках расширения разрешите работу в приватных вкладках.\n"
    "2. Откройте приватную вкладку, войдите в запасной аккаунт на youtube.com.\n"
    "3. Нажмите на расширение, Export: файл cookies.txt сохранится в Загрузки. Закройте приватную вкладку, "
    "из аккаунта не выходите.\n"
    "4. Нажмите Загрузить ниже и отправьте этот файл сюда.\n\n"
    "На iPhone расширения не работают, там проще один раз сделать это с компьютера.")


async def cookies_screen(target, finder: Finder, note: str = "") -> None:
    m = finder.music
    status = "загружены" if m.has_cookies() else "нет"
    yt = "не отдаёт треки, бот ищет на SoundCloud" if m.youtube_blocked() else "без ошибок"
    js = "есть" if deno_path() else "нет, обновите бота"
    rows = [[("📤 Загрузить", "a:ck:up"), ("🧪 Проверить", "a:ck:test")]]
    if m.has_cookies():
        rows.append([("🗑 Удалить куки", "a:ck:del")])
    await show(target, f"{note}🍪 <b>Куки YouTube</b>\n\nКуки: <b>{status}</b>\nJS-движок: <b>{js}</b>\n"
               f"YouTube: <b>{yt}</b>\n\n{COOKIES_HELP}",
               kb(rows + [[BACK]]))


@router.callback_query(F.data == "a:ck")
async def cb_cookies(cb: CallbackQuery, state: FSMContext, finder: Finder) -> None:
    await state.clear()
    await cookies_screen(cb, finder)


@router.callback_query(F.data == "a:ck:up")
async def cb_cookies_up(cb: CallbackQuery, state: FSMContext) -> None:
    await state.set_state(A.cookies)
    await show(cb, "📤 Отправьте файл cookies.txt документом.", kb([[("Отмена", "a:ck")]]))


@router.message(A.cookies, F.document)
async def on_cookies(message: Message, state: FSMContext, bot: Bot, finder: Finder) -> None:
    doc = message.document
    if doc.file_size and doc.file_size > 1024 * 1024:
        return await message.answer("Файл слишком большой для куки. Нужен cookies.txt.")
    buf = await bot.download(doc)
    data = buf.read() if buf else b""
    text = data.decode("utf-8", "ignore")
    if "youtube.com" not in text or "\t" not in text:
        return await message.answer("Это не похоже на cookies.txt с куками youtube.com. Экспортируйте ещё раз.")
    path = finder.music.cookies
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    with open(path, "wb") as f:
        f.write(data)
    os.chmod(path, 0o600)
    finder.music.yt_blocked_until = 0
    with contextlib.suppress(TelegramBadRequest):
        await message.delete()                     # куки в переписке хранить незачем
    await state.clear()
    await cookies_screen(message, finder, "✅ Куки сохранены, сообщение с файлом удалено.\n\n")


@router.callback_query(F.data == "a:ck:del")
async def cb_cookies_del(cb: CallbackQuery, finder: Finder) -> None:
    with contextlib.suppress(OSError):
        os.remove(finder.music.cookies)
    await cookies_screen(cb, finder, "Куки удалены.\n\n")


@router.callback_query(F.data == "a:ck:test")
async def cb_cookies_test(cb: CallbackQuery, finder: Finder) -> None:
    await cb.answer("Проверяю, это займёт до минуты")
    m = finder.music
    m.yt_blocked_until = 0
    found = [c for c in await m.search("miyagi captain") if c["id"].startswith("yt:")]
    if not found:
        return await cookies_screen(cb, finder, "❌ YouTube не отвечает на поиск.\n\n")
    try:
        dl = await m.download(found[0])
    except MusicError as exc:
        return await cookies_screen(cb, finder, f"❌ YouTube не дал скачать: {esc(str(exc))}\n\n")
    cleanup(dl.path)
    await cookies_screen(cb, finder, "✅ YouTube отдаёт треки.\n\n")


# ---------- бан-лист ----------

@router.callback_query(F.data == "a:bans")
async def cb_bans(cb: CallbackQuery, db: Database) -> None:
    rows = await db.banned_users()
    if not rows:
        return await show(cb, "🚫 <b>Бан</b>\n\nПусто. Админ чата банит командой /ban ответом на сообщение или трек.",
                          kb([[BACK]]))
    buttons = []
    for r in rows:
        name = ("@" + r["username"]) if r["username"] else (r["name"] or str(r["id"]))
        buttons.append([(f"✅ {name}"[:60], f"a:unban:{r['id']}")])
    await show(cb, f"🚫 <b>Бан</b> ({len(rows)})\n\nНажмите, чтобы разбанить.", kb(buttons + [[BACK]]))


@router.callback_query(F.data.startswith("a:unban:"))
async def cb_unban(cb: CallbackQuery, db: Database) -> None:
    await db.set_banned(int(cb.data.split(":")[2]), False)
    await cb_bans(cb, db)


# ---------- всё прочее, пока владелец в админке, в группу не уходит ----------

@router.message(StateFilter(A))
async def on_unexpected(message: Message) -> None:
    await message.answer("Следуйте подсказке выше или нажмите Отмена. Панель управления: /admin")


# ---------- нажатия в старых меню после перезапуска ----------

@router.callback_query(StateFilter("*"))
async def cb_stale(cb: CallbackQuery) -> None:
    await cb.answer("Меню устарело. Откройте /admin заново")
