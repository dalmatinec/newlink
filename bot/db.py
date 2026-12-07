"""SQLite: пользователи, чаты, кэш треков, поиски, настройки."""

from __future__ import annotations

import json
import time

import aiosqlite

SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    id          INTEGER PRIMARY KEY,
    username    TEXT NOT NULL DEFAULT '',
    name        TEXT NOT NULL DEFAULT '',
    started     INTEGER NOT NULL DEFAULT 0,   -- нажимал старт в личке
    blocked     INTEGER NOT NULL DEFAULT 0,   -- заблокировал бота
    banned      INTEGER NOT NULL DEFAULT 0,
    searches    INTEGER NOT NULL DEFAULT 0,
    first_seen  INTEGER NOT NULL,
    last_seen   INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS chats (
    id       INTEGER PRIMARY KEY,
    title    TEXT NOT NULL DEFAULT '',
    allowed  INTEGER NOT NULL DEFAULT 0,
    added    INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS tracks (                 -- библиотека: что уже загружено в Telegram
    source_id  TEXT PRIMARY KEY,                    -- yt:<id> или sc:<id>
    title      TEXT NOT NULL,
    performer  TEXT NOT NULL,
    duration   INTEGER NOT NULL,
    file_id    TEXT NOT NULL,
    hits       INTEGER NOT NULL DEFAULT 0,
    added      INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS queries (                -- запрос → варианты, чтобы не искать дважды
    query      TEXT PRIMARY KEY,
    results    TEXT NOT NULL,
    created    INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS searches (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id    INTEGER NOT NULL,
    chat_id    INTEGER NOT NULL,
    query      TEXT NOT NULL,
    results    TEXT NOT NULL DEFAULT '[]',
    found      INTEGER NOT NULL DEFAULT 0,
    msg_id     INTEGER NOT NULL DEFAULT 0,     -- сообщение бота с треком
    created    INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS searches_created ON searches(created);
CREATE INDEX IF NOT EXISTS searches_msg ON searches(chat_id, msg_id);
CREATE TABLE IF NOT EXISTS subs (                   -- обязательная подписка: каналы и чаты
    chat_id  INTEGER PRIMARY KEY,                   -- у ссылок без проверки условный номер > 9e12
    title    TEXT NOT NULL DEFAULT '',
    link     TEXT NOT NULL,
    checked  INTEGER NOT NULL DEFAULT 1             -- 0: бот не админ, подписку проверить нельзя
);
CREATE TABLE IF NOT EXISTS sub_seen (               -- кто уже нажал Проверить для ссылок без проверки
    user_id  INTEGER NOT NULL,
    chat_id  INTEGER NOT NULL,
    PRIMARY KEY (user_id, chat_id)
);
CREATE TABLE IF NOT EXISTS settings (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
"""

DEFAULT_WELCOME = ("🎧 Бот ищет музыку.\n\n"
                   "Напишите сюда название трека или исполнителя. В чате пишите так: трек и название, "
                   "например <b>трек низнайк асха</b>")

DEFAULTS = {
    "welcome": DEFAULT_WELCOME,
    "cooldown": "12",      # секунд между поисками одного человека
    "hourly": "30",        # поисков в час на человека
    "need_start": "1",     # искать в чате можно только после старта в личке
    "sub_on": "0",         # обязательная подписка выключена, пока владелец не включит
    "sub_groups": "0",     # проверять подписку и при поиске в чатах (по умолчанию только в личке)
}

QUERY_TTL = 30 * 86400    # варианты по запросу храним месяц


class Database:
    def __init__(self, path: str) -> None:
        self.path = path
        self.conn: aiosqlite.Connection | None = None
        self._settings: dict[str, str] = dict(DEFAULTS)

    async def connect(self) -> None:
        self.conn = await aiosqlite.connect(self.path)
        self.conn.row_factory = aiosqlite.Row
        await self.conn.execute("PRAGMA journal_mode=WAL")
        await self.conn.executescript(SCHEMA)
        try:   # база от прошлой версии
            await self.conn.execute("ALTER TABLE subs ADD COLUMN checked INTEGER NOT NULL DEFAULT 1")
        except aiosqlite.OperationalError:
            pass
        await self.conn.commit()
        async with self.conn.execute("SELECT key, value FROM settings") as cur:
            for row in await cur.fetchall():
                self._settings[row["key"]] = row["value"]

    async def close(self) -> None:
        if self.conn:
            await self.conn.close()

    async def _one(self, sql: str, args: tuple = ()):
        async with self.conn.execute(sql, args) as cur:
            return await cur.fetchone()

    async def _all(self, sql: str, args: tuple = ()) -> list:
        async with self.conn.execute(sql, args) as cur:
            return list(await cur.fetchall())

    async def _run(self, sql: str, args: tuple = ()) -> None:
        await self.conn.execute(sql, args)
        await self.conn.commit()

    # ---------- настройки ----------

    def get(self, key: str) -> str:
        return self._settings.get(key, DEFAULTS.get(key, ""))

    def num(self, key: str) -> int:
        try:
            return int(self.get(key))
        except ValueError:
            return int(DEFAULTS[key])

    async def set(self, key: str, value: str) -> None:
        self._settings[key] = value
        await self._run("INSERT INTO settings(key, value) VALUES(?, ?) "
                        "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, value))

    # ---------- пользователи ----------

    async def touch_user(self, user_id: int, username: str, name: str, started: bool = False) -> aiosqlite.Row:
        now = int(time.time())
        await self.conn.execute(
            "INSERT INTO users(id, username, name, started, first_seen, last_seen) VALUES(?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(id) DO UPDATE SET username=excluded.username, name=excluded.name, "
            "last_seen=excluded.last_seen" + (", started=1, blocked=0" if started else ""),
            (user_id, username, name, int(started), now, now))
        await self.conn.commit()
        return await self.user(user_id)

    async def user(self, user_id: int):
        return await self._one("SELECT * FROM users WHERE id=?", (user_id,))

    async def set_blocked(self, user_id: int, blocked: bool = True) -> None:
        await self._run("UPDATE users SET blocked=? WHERE id=?", (int(blocked), user_id))

    async def set_banned(self, user_id: int, banned: bool) -> None:
        now = int(time.time())
        await self._run("INSERT INTO users(id, first_seen, last_seen, banned) VALUES(?, ?, ?, ?) "
                        "ON CONFLICT(id) DO UPDATE SET banned=excluded.banned", (user_id, now, now, int(banned)))

    async def banned_users(self, limit: int = 40) -> list:
        return await self._all("SELECT * FROM users WHERE banned=1 ORDER BY last_seen DESC LIMIT ?", (limit,))

    async def audience(self) -> list[int]:
        return [r[0] for r in await self._all(
            "SELECT id FROM users WHERE started=1 AND blocked=0 AND banned=0 ORDER BY id")]

    async def searches_since(self, user_id: int, since: float) -> int:
        row = await self._one("SELECT COUNT(*) FROM searches WHERE user_id=? AND created>=?", (user_id, int(since)))
        return row[0]

    # ---------- чаты ----------

    async def chat(self, chat_id: int):
        return await self._one("SELECT * FROM chats WHERE id=?", (chat_id,))

    async def save_chat(self, chat_id: int, title: str, allowed: bool | None = None) -> None:
        now = int(time.time())
        await self.conn.execute("INSERT INTO chats(id, title, added) VALUES(?, ?, ?) "
                                "ON CONFLICT(id) DO UPDATE SET title=excluded.title", (chat_id, title, now))
        if allowed is not None:
            await self.conn.execute("UPDATE chats SET allowed=? WHERE id=?", (int(allowed), chat_id))
        await self.conn.commit()

    async def is_allowed(self, chat_id: int) -> bool:
        row = await self.chat(chat_id)
        return bool(row and row["allowed"])

    async def chats(self) -> list:
        return await self._all("SELECT * FROM chats ORDER BY allowed DESC, added DESC")

    async def forget_chat(self, chat_id: int) -> None:
        await self._run("DELETE FROM chats WHERE id=?", (chat_id,))

    async def move_chat(self, old_id: int, new_id: int) -> None:
        await self._run("UPDATE chats SET id=? WHERE id=?", (new_id, old_id))

    # ---------- библиотека треков ----------

    async def track(self, source_id: str):
        return await self._one("SELECT * FROM tracks WHERE source_id=?", (source_id,))

    async def save_track(self, source_id: str, title: str, performer: str, duration: int, file_id: str) -> None:
        await self._run("INSERT OR REPLACE INTO tracks(source_id, title, performer, duration, file_id, added) "
                        "VALUES(?, ?, ?, ?, ?, ?)", (source_id, title, performer, duration, file_id, int(time.time())))

    async def hit(self, source_id: str) -> None:
        await self._run("UPDATE tracks SET hits=hits+1 WHERE source_id=?", (source_id,))

    async def drop_track(self, source_id: str) -> None:
        await self._run("DELETE FROM tracks WHERE source_id=?", (source_id,))

    async def cached_query(self, query: str) -> list[dict] | None:
        row = await self._one("SELECT results, created FROM queries WHERE query=?", (query,))
        if not row or time.time() - row["created"] > QUERY_TTL:
            return None
        return json.loads(row["results"])

    async def save_query(self, query: str, results: list[dict]) -> None:
        await self._run("INSERT OR REPLACE INTO queries(query, results, created) VALUES(?, ?, ?)",
                        (query, json.dumps(results, ensure_ascii=False), int(time.time())))

    # ---------- поиски ----------

    async def add_search(self, user_id: int, chat_id: int, query: str) -> int:
        cur = await self.conn.execute("INSERT INTO searches(user_id, chat_id, query, created) VALUES(?, ?, ?, ?)",
                                      (user_id, chat_id, query, int(time.time())))
        await self.conn.execute("UPDATE users SET searches=searches+1 WHERE id=?", (user_id,))
        await self.conn.commit()
        return cur.lastrowid

    async def finish_search(self, search_id: int, results: list[dict], found: bool, msg_id: int = 0) -> None:
        await self._run("UPDATE searches SET results=?, found=?, msg_id=CASE WHEN ?>0 THEN ? ELSE msg_id END "
                        "WHERE id=?", (json.dumps(results, ensure_ascii=False), int(found), msg_id, msg_id, search_id))

    async def search_by_msg(self, chat_id: int, msg_id: int):
        return await self._one("SELECT * FROM searches WHERE chat_id=? AND msg_id=?", (chat_id, msg_id))

    async def search(self, search_id: int):
        return await self._one("SELECT * FROM searches WHERE id=?", (search_id,))

    # ---------- обязательная подписка ----------

    async def subs(self) -> list:
        return await self._all("SELECT * FROM subs ORDER BY rowid")

    async def add_sub(self, chat_id: int | None, title: str, link: str, checked: bool = True) -> None:
        if chat_id is None:     # ссылка без проверки: условный номер, с настоящими ID чатов не пересекается
            row = await self._one("SELECT MAX(chat_id) FROM subs")
            chat_id = max(9_000_000_000_000, (row[0] or 0) + 1)
        await self._run("INSERT OR REPLACE INTO subs(chat_id, title, link, checked) VALUES(?, ?, ?, ?)",
                        (chat_id, title, link, int(checked)))

    async def del_sub(self, chat_id: int) -> None:
        await self._run("DELETE FROM subs WHERE chat_id=?", (chat_id,))
        await self._run("DELETE FROM sub_seen WHERE chat_id=?", (chat_id,))

    async def sub_seen(self, user_id: int) -> set[int]:
        return {r[0] for r in await self._all("SELECT chat_id FROM sub_seen WHERE user_id=?", (user_id,))}

    async def mark_sub_seen(self, user_id: int, chat_ids: list[int]) -> None:
        await self.conn.executemany("INSERT OR IGNORE INTO sub_seen(user_id, chat_id) VALUES(?, ?)",
                                    [(user_id, c) for c in chat_ids])
        await self.conn.commit()

    # ---------- статистика ----------

    async def stats(self) -> dict[str, int]:
        day = int(time.time()) - 86400
        u = await self._one("SELECT COUNT(*), COALESCE(SUM(started=1 AND blocked=0), 0), "
                            "COALESCE(SUM(banned), 0) FROM users")
        s = await self._one("SELECT COUNT(*), COALESCE(SUM(found), 0) FROM searches WHERE created>=?", (day,))
        t = await self._one("SELECT COUNT(*) FROM tracks")
        c = await self._one("SELECT COUNT(*) FROM chats WHERE allowed=1")
        return {"users": u[0], "active": u[1], "banned": u[2], "day": s[0], "day_found": s[1],
                "tracks": t[0], "chats": c[0]}

    async def top_queries(self, limit: int = 10) -> list:
        return await self._all("SELECT query, COUNT(*) n FROM searches WHERE created>=? "
                               "GROUP BY query ORDER BY n DESC LIMIT ?", (int(time.time()) - 7 * 86400, limit))

    async def top_users(self, limit: int = 10) -> list:
        return await self._all("SELECT * FROM users WHERE searches>0 ORDER BY searches DESC LIMIT ?", (limit,))
