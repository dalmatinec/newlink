"""Проверка без Telegram и без YouTube: фейковая сессия и фейковый поиск."""

from __future__ import annotations

import datetime as dt
import itertools
import os

import pytest
from aiogram import Bot
from aiogram.client.session.base import BaseSession
from aiogram.types import Audio, Chat, Message, MessageId, User

from bot import subs, triggers
from bot.__main__ import build_dispatcher
from bot.broadcast import Broadcast
from bot.config import Config
from bot.db import Database
from bot.handlers import search as search_mod, group as group_mod
from bot.music import Downloaded, MusicError, clean, rank
from bot.service import Finder

OWNER, ADMIN, USER, OTHER = 100, 500, 300, 400
CHAT, STRANGER_CHAT = -1001, -1009
BOT_ID = 999


# ---------- фейки ----------

class FakeSession(BaseSession):
    def __init__(self) -> None:
        super().__init__()
        self.calls: list = []
        self.ids = itertools.count(5000)
        self.admins = {ADMIN}
        self.left: set[tuple[int, int]] = set()      # (чат, человек): не подписан

    async def close(self) -> None:
        pass

    async def stream_content(self, *a, **k):
        yield b""

    async def make_request(self, bot, method, timeout=None):
        name = type(method).__name__
        self.calls.append((name, method))
        if name == "GetMe":
            return User(id=BOT_ID, is_bot=True, first_name="Music", username="music_bot")
        if name == "GetChatMember":
            from aiogram.types import ChatMemberLeft, ChatMemberMember, ChatMemberOwner
            u = User(id=method.user_id, is_bot=False, first_name="x")
            if (method.chat_id, method.user_id) in self.left:
                return ChatMemberLeft(user=u)
            if method.user_id in self.admins:
                return ChatMemberOwner(user=u, is_anonymous=False)
            return ChatMemberMember(user=u)
        if method.__returning__ is bool:
            return True
        if name == "CopyMessage":
            return MessageId(message_id=next(self.ids))
        chat_id = getattr(method, "chat_id", 0) or 0
        extra = {}
        if name in ("SendAudio", "EditMessageMedia"):
            extra["audio"] = Audio(file_id=f"FILE{next(self.ids)}", file_unique_id="u", duration=200)
        return Message(message_id=next(self.ids), date=dt.datetime.now(),
                       chat=Chat(id=chat_id, type="private" if chat_id > 0 else "supergroup"), **extra)

    def of(self, name: str) -> list:
        return [m for n, m in self.calls if n == name]


class FakeMusic:
    def __init__(self, tmp: str) -> None:
        self.tmp = tmp
        self.cookies = os.path.join(tmp, "cookies.txt")
        self.yt_blocked_until = 0
        self.downloads = 0
        self.searches = 0
        self.yt_fails = False
        self.block_news = False
        self.results = {
            "низнайк асха": [
                {"id": "yt:aaa", "url": "u1", "title": "Асха", "performer": "Низнайк", "duration": 217},
                {"id": "yt:bbb", "url": "u2", "title": "Асха (slowed)", "performer": "Низнайк", "duration": 250},
                {"id": "yt:ccc", "url": "u3", "title": "Асха live", "performer": "Низнайк", "duration": 230},
            ]}

        self.blocked = False

    def youtube_blocked(self) -> bool:
        return self.blocked

    def has_cookies(self) -> bool:
        return os.path.exists(self.cookies)

    async def search(self, query: str, limit: int = 6) -> list[dict]:
        self.searches += 1
        return self.results.get(triggers.normalize(query), [])

    async def search_soundcloud(self, query: str, limit: int = 6) -> list[dict]:
        return [{"id": "sc:1", "url": "s", "title": "Асха", "performer": "Низнайк", "duration": 217}]

    async def download(self, cand: dict) -> Downloaded:
        if cand["id"].startswith("yt:") and self.yt_fails:
            self.block_news = not self.blocked
            self.blocked = True
            raise MusicError("YouTube просит войти в аккаунт")
        self.downloads += 1
        path = os.path.join(self.tmp, cand["id"].replace(":", "_") + ".m4a")
        with open(path, "wb") as f:
            f.write(b"x")
        return Downloaded(path, None, cand["title"], cand["performer"], cand["duration"])


def u(uid: int, username: str | None = None, is_bot: bool = False) -> dict:
    d = {"id": uid, "is_bot": is_bot, "first_name": f"U{uid}"}
    if username:
        d["username"] = username
    return d


_mid = itertools.count(1)


def msg(chat_id: int, from_id: int, text: str | None = None, **extra) -> dict:
    chat = ({"id": chat_id, "type": "private", "first_name": "x"} if chat_id > 0
            else {"id": chat_id, "type": "supergroup", "title": "Cruise"})
    m = {"message_id": next(_mid), "date": 1700000000, "chat": chat, "from": u(from_id)}
    if text is not None:
        m["text"] = text
        if text.startswith("/"):
            m["entities"] = [{"type": "bot_command", "offset": 0, "length": len(text.split()[0])}]
    m.update(extra)
    return m


class Env:
    def __init__(self, dp, bot, session, db, music):
        self.dp, self.bot, self.s, self.db, self.music = dp, bot, session, db, music

    async def send(self, message: dict) -> None:
        await self.dp.feed_raw_update(self.bot, {"update_id": next(_mid), "message": message})

    async def click(self, from_id: int, data: str, chat_id: int, message_id: int) -> None:
        chat = ({"id": chat_id, "type": "private", "first_name": "x"} if chat_id > 0
                else {"id": chat_id, "type": "supergroup", "title": "Cruise"})
        await self.dp.feed_raw_update(self.bot, {"update_id": next(_mid), "callback_query": {
            "id": str(next(_mid)), "from": u(from_id), "chat_instance": "1", "data": data,
            "message": {"message_id": message_id, "date": 1700000000, "chat": chat,
                        "audio": {"file_id": "F", "file_unique_id": "u", "duration": 1}}}})

    async def added(self, chat_id: int, by: int) -> None:
        await self.dp.feed_raw_update(self.bot, {"update_id": next(_mid), "my_chat_member": {
            "chat": {"id": chat_id, "type": "supergroup", "title": "Chat"}, "from": u(by), "date": 1700000000,
            "old_chat_member": {"status": "left", "user": u(BOT_ID, is_bot=True)},
            "new_chat_member": {"status": "member", "user": u(BOT_ID, is_bot=True)}}})


_dp = None


@pytest.fixture
async def env(tmp_path):
    global _dp
    search_mod._last.clear()
    group_mod._gate_shown.clear()
    subs._ok.clear()
    db = Database(str(tmp_path / "t.db"))
    await db.connect()
    config = Config(bot_token=f"{BOT_ID}:x", owner_ids=frozenset({OWNER}), data_dir=str(tmp_path), db_path="",
                    proxy=None, broadcast_rate=1000, cookies=str(tmp_path / "cookies.txt"), max_minutes=15,
                    downloads=2, storage_chat=OWNER)
    music = FakeMusic(str(tmp_path))
    if _dp is None:
        _dp = build_dispatcher(config, db, music)
    _dp["db"] = db
    _dp["config"] = config
    _dp["finder"] = Finder(db, music)
    _dp["broadcast"] = Broadcast(1000)
    session = FakeSession()
    bot = Bot(f"{BOT_ID}:x", session=session)
    yield Env(_dp, bot, session, db, music)
    await db.close()


async def ready(env: Env, uid: int = USER) -> None:
    """Чат разрешён, человек нажал старт."""
    await env.added(CHAT, OWNER)
    await env.send(msg(uid, uid, "/start"))
    search_mod._last.clear()


def audios(env: Env, chat_id: int = CHAT) -> list:
    return [m for m in env.s.of("SendAudio") if m.chat_id == chat_id]


# ---------- триггеры и выбор варианта ----------

@pytest.mark.parametrize("text,expected", [
    ("трек низнайк асха", ("низнайк асха", True)),
    ("Song: Nirvana smells like teen spirit", ("Nirvana smells like teen spirit", True)),
    ("найди асха", ("асха", False)),
    ("найти бы работу?", None),
    ("найти бы нормальную работу в этом городе где нет ничего и никого вообще совсем", None),
    ("@music_bot трек асха", ("асха", True)),
    ("@other_bot асха", None),
    ("привет всем", None),
    ("трек", None),
    ("трекер сломался", None),
])
def test_triggers(text, expected):
    t = triggers.parse(text, "music_bot")
    assert (t and (t.query, t.strict)) == expected


def test_soft_trigger_ignored_when_reply_to_other():
    assert triggers.parse("найди асха", "music_bot", reply_to_other=True) is None
    assert triggers.parse("трек асха", "music_bot", reply_to_other=True) is not None


def test_clean_and_rank():
    assert clean("Асха", "Низнайк - Topic") == ("Низнайк", "Асха")
    assert clean("Miyagi - Captain (Official Video)", "MiyaGi") == ("Miyagi", "Captain")
    found = [
        {"id": "yt:1", "raw_title": "Асха (slowed + reverb)", "uploader": "x", "duration": 240},
        {"id": "yt:2", "raw_title": "Низнайк - Асха", "uploader": "Низнайк", "duration": 217},
        {"id": "yt:3", "raw_title": "Асха 1 hour", "uploader": "x", "duration": 3600},
    ]
    ranked = rank(found, "низнайк асха", 900)
    assert [c["id"] for c in ranked] == ["yt:2", "yt:1"]


# ---------- белый список ----------

async def test_stranger_adds_bot_it_leaves(env):
    await env.added(STRANGER_CHAT, OTHER)
    assert env.s.of("LeaveChat")
    assert not await env.db.is_allowed(STRANGER_CHAT)


async def test_owner_adds_bot_chat_allowed(env):
    await env.added(CHAT, OWNER)
    assert await env.db.is_allowed(CHAT)
    assert not env.s.of("LeaveChat")


async def test_not_allowed_chat_ignored(env):
    await env.send(msg(USER, USER, "/start"))
    await env.send(msg(STRANGER_CHAT, USER, "трек низнайк асха"))
    assert not env.s.of("SendAudio") and env.music.searches == 0


# ---------- старт в личке ----------

async def test_gate_until_start(env):
    await env.added(CHAT, OWNER)
    await env.send(msg(CHAT, USER, "трек низнайк асха"))
    assert not audios(env)
    gate = env.s.of("SendMessage")[-1]
    assert "нажмите старт" in gate.text
    assert gate.reply_markup.inline_keyboard[0][0].url == "https://t.me/music_bot?start=go"
    await env.send(msg(USER, USER, "/start go"))
    assert "Готово" in env.s.of("SendMessage")[-1].text
    await env.send(msg(CHAT, USER, "трек низнайк асха"))
    sent = audios(env)[-1]
    assert sent.title == "Асха" and sent.performer == "Низнайк"
    assert sent.reply_markup.inline_keyboard[0][0].text == "🔁 Не то"
    reactions = env.s.of("SetMessageReaction")
    assert reactions[0].reaction[0].emoji == "👀" and reactions[-1].reaction == []


async def test_blocked_user_gets_gate_again(env):
    await ready(env)
    await env.db.set_blocked(USER, True)
    await env.send(msg(CHAT, USER, "трек низнайк асха"))
    assert not audios(env)


# ---------- поиск ----------

async def test_library_reused_second_time(env):
    await ready(env)
    await ready(env, OTHER)
    await env.send(msg(CHAT, USER, "трек низнайк асха"))
    await env.send(msg(CHAT, OTHER, "трек Низнайк, Асха!"))
    assert env.music.downloads == 1 and env.music.searches == 1
    assert isinstance(audios(env)[-1].audio, str) and audios(env)[-1].audio.startswith("FILE")


async def test_cooldown(env):
    await ready(env)
    await env.send(msg(CHAT, USER, "трек низнайк асха"))
    await env.send(msg(CHAT, USER, "трек низнайк асха"))
    assert len(audios(env)) == 1
    assert "Подождите" in env.s.of("SendMessage")[-1].text


async def test_not_found_strict_and_soft(env):
    await ready(env)
    await env.send(msg(CHAT, USER, "найди неизвестное"))
    assert not [m for m in env.s.of("SendMessage") if m.chat_id == CHAT and "Не нашёл" in m.text]
    search_mod._last.clear()
    await env.send(msg(CHAT, USER, "трек неизвестное"))
    assert "Не нашёл" in env.s.of("SendMessage")[-1].text


async def test_other_bots_ignored(env):
    await ready(env)
    m = msg(CHAT, 777, "трек низнайк асха")
    m["from"]["is_bot"] = True
    await env.send(m)
    assert not audios(env)


async def test_private_search_plain_text(env):
    await env.send(msg(USER, USER, "низнайк асха"))
    assert audios(env, USER)[-1].title == "Асха"


# ---------- кнопка «Не то» ----------

async def test_alt_only_for_searcher_and_pick_replaces(env):
    await ready(env)
    await env.send(msg(CHAT, USER, "трек низнайк асха"))
    row = await env.db._one("SELECT * FROM searches ORDER BY id DESC")
    sid, mid = row["id"], row["msg_id"]
    await env.click(OTHER, f"alt:{sid}", CHAT, mid)
    assert "для того, кто искал" in env.s.of("AnswerCallbackQuery")[-1].text
    assert not env.s.of("EditMessageReplyMarkup")
    await env.click(USER, f"alt:{sid}", CHAT, mid)
    kb = env.s.of("EditMessageReplyMarkup")[-1].reply_markup.inline_keyboard
    assert kb[0][0].text.startswith("Низнайк - Асха (slowed)") and kb[-1][0].text == "✖️ Оставить этот"
    await env.click(USER, f"pick:{sid}:1", CHAT, mid)
    edit = env.s.of("EditMessageMedia")[-1]
    assert edit.message_id == mid and edit.media.title == "Асха (slowed)"
    row = await env.db.search(sid)
    assert '"yt:bbb"' in row["results"].split("},")[0]


# ---------- бан ----------

async def test_ban_by_reply_to_track(env):
    await ready(env)
    await env.send(msg(CHAT, USER, "трек низнайк асха"))
    row = await env.db._one("SELECT * FROM searches ORDER BY id DESC")
    track_msg = {**msg(CHAT, BOT_ID, None), "message_id": row["msg_id"]}
    await env.send(msg(CHAT, OTHER, "/ban", reply_to_message=track_msg))
    assert not (await env.db.user(USER))["banned"]
    await env.send(msg(CHAT, ADMIN, "/ban", reply_to_message=track_msg))
    assert (await env.db.user(USER))["banned"]
    search_mod._last.clear()
    n = len(audios(env))
    await env.send(msg(CHAT, USER, "трек низнайк асха"))
    assert len(audios(env)) == n


# ---------- панель ----------

async def test_admin_panel(env):
    await ready(env)
    await env.send(msg(OWNER, OWNER, "/admin"))
    assert "Панель управления" in env.s.of("SendMessage")[-1].text
    await env.click(OWNER, "a:lim:cooldown", OWNER, 1)
    assert env.db.num("cooldown") == 20
    await env.click(OWNER, "a:lim:need_start", OWNER, 1)
    assert env.db.num("need_start") == 0
    await env.click(OWNER, f"a:chat:{CHAT}", OWNER, 1)
    assert not await env.db.is_allowed(CHAT)


async def test_youtube_blocked_falls_back_to_soundcloud(env):
    await ready(env)
    env.music.yt_fails = True
    await env.send(msg(CHAT, USER, "трек низнайк асха"))
    sent = audios(env)[-1]
    assert sent.title == "Асха"
    assert await env.db.track("sc:1") is not None
    row = await env.db._one("SELECT * FROM searches ORDER BY id DESC")
    assert row["found"] == 1 and '"sc:1"' in row["results"]
    alerts = [m for m in env.s.of("SendMessage") if m.chat_id == OWNER and "YouTube перестал" in m.text]
    assert len(alerts) == 1


# ---------- обязательная подписка ----------

async def test_subscription_required_in_private(env):
    CHANNEL = -100500
    await env.db.add_sub(CHANNEL, "Наш канал", "https://t.me/our")
    await env.click(OWNER, "a:sub:on", OWNER, 1)
    assert env.db.num("sub_on") == 1
    env.s.left.add((CHANNEL, USER))
    await env.send(msg(USER, USER, "низнайк асха"))
    assert not audios(env, USER)
    gate = env.s.of("SendMessage")[-1]
    assert gate.text == subs.TEXT and gate.reply_markup.inline_keyboard[0][0].url == "https://t.me/our"
    await env.click(USER, "sub:check", USER, 1)
    assert env.s.of("AnswerCallbackQuery")[-1].show_alert
    env.s.left.clear()
    await env.click(USER, "sub:check", USER, 1)
    assert "Спасибо" in env.s.of("EditMessageText")[-1].text
    await env.send(msg(USER, USER, "низнайк асха"))
    assert audios(env, USER)


async def test_subscription_off_by_default_and_groups_optional(env):
    CHANNEL = -100500
    await env.db.add_sub(CHANNEL, "Наш канал", "https://t.me/our")
    env.s.left.add((CHANNEL, USER))
    await ready(env)
    await env.send(msg(CHAT, USER, "трек низнайк асха"))       # подписка выключена: ищет
    assert len(audios(env)) == 1
    await env.db.set("sub_on", "1")
    search_mod._last.clear()
    await env.send(msg(CHAT, USER, "трек низнайк асха"))       # включена, но только для лички
    assert len(audios(env)) == 2
    await env.db.set("sub_groups", "1")
    search_mod._last.clear()
    await env.send(msg(CHAT, USER, "трек низнайк асха"))
    assert len(audios(env)) == 2
    assert env.s.of("SendMessage")[-1].text == subs.TEXT


# ---------- ответ реплаем, без упоминания ----------

async def test_track_is_reply_without_mention(env):
    await ready(env)
    m = msg(CHAT, USER, "трек низнайк асха")
    await env.send(m)
    sent = audios(env)[-1]
    assert sent.reply_to_message_id == m["message_id"]
    assert sent.caption is None


# ---------- инлайн ----------

async def inline(env, uid, query):
    await env.dp.feed_raw_update(env.bot, {"update_id": next(_mid), "inline_query": {
        "id": str(next(_mid)), "from": u(uid), "query": query, "offset": ""}})
    return env.s.of("AnswerInlineQuery")[-1]


async def test_inline_gate_and_results(env):
    ans = await inline(env, OTHER, "низнайк асха")
    assert ans.results == [] and ans.button.start_parameter == "go"
    await env.send(msg(USER, USER, "/start"))
    group_mod_inline = __import__("bot.handlers.inline", fromlist=["x"])
    group_mod_inline._last_inline.clear()
    ans = await inline(env, USER, "низнайк асха")
    assert [r.type for r in ans.results] == ["article"] * 3
    first = ans.results[0]
    assert first.id == "yt:aaa" and first.reply_markup is not None
    await env.dp.feed_raw_update(env.bot, {"update_id": next(_mid), "chosen_inline_result": {
        "result_id": "yt:aaa", "from": u(USER), "query": "низнайк асха", "inline_message_id": "IM1"}})
    stored = [m for m in env.s.of("SendAudio") if m.chat_id == OWNER][-1]
    assert stored.disable_notification
    edit = env.s.of("EditMessageMedia")[-1]
    assert edit.inline_message_id == "IM1" and edit.media.media.startswith("FILE")
    group_mod_inline._last_inline.clear()
    ans = await inline(env, USER, "низнайк асха")
    assert ans.results[0].type == "audio"            # теперь из библиотеки, отправится сразу


# ---------- куки через панель ----------

async def test_cookies_upload(env, monkeypatch):
    content = b"# Netscape HTTP Cookie File\n.youtube.com\tTRUE\t/\tTRUE\t0\tSID\tabc\n"

    async def fake_download(self, file, destination=None, **kw):
        import io
        return io.BytesIO(content)
    monkeypatch.setattr(Bot, "download", fake_download)
    await env.click(OWNER, "a:ck:up", OWNER, 1)
    await env.send(msg(OWNER, OWNER, None, document={"file_id": "D", "file_unique_id": "d", "file_name": "cookies.txt",
                                                     "file_size": len(content)}))
    assert open(env.music.cookies, "rb").read() == content
    assert oct(os.stat(env.music.cookies).st_mode)[-3:] == "600"
    assert env.s.of("DeleteMessage")
    assert "Куки сохранены" in env.s.of("SendMessage")[-1].text



async def test_unchecked_link_shown_once(env):
    await env.click(OWNER, "a:sub:add", OWNER, 1)
    await env.send(msg(OWNER, OWNER, "Канал клиента - https://t.me/+AbCdEf"))
    rows = await env.db.subs()
    assert len(rows) == 1 and not rows[0]["checked"] and rows[0]["title"] == "Канал клиента"
    await env.click(OWNER, "a:sub:on", OWNER, 1)
    await env.send(msg(USER, USER, "низнайк асха"))
    assert env.s.of("SendMessage")[-1].reply_markup.inline_keyboard[0][0].url == "https://t.me/+AbCdEf"
    await env.click(USER, "sub:check", USER, 1)
    assert "Спасибо" in env.s.of("EditMessageText")[-1].text
    subs._ok.clear()
    await env.send(msg(USER, USER, "низнайк асха"))
    assert audios(env, USER)
