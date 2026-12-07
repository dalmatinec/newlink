"""Проверка поиска на сервере без Telegram:
    .venv/bin/python -m bot.check "низнайк асха"
Ищет, скачивает первый вариант и пишет, что получилось."""

from __future__ import annotations

import asyncio
import os
import sys

from bot.config import load_dotenv
from bot.music import Music, MusicError, cleanup, fmt_duration


async def main(query: str) -> None:
    load_dotenv()
    os.makedirs("data/tmp", exist_ok=True)
    cookies = os.environ.get("COOKIES_FILE") or None
    music = Music("data/tmp", cookies if cookies and os.path.exists(cookies) else None)
    print(f"Ищу: {query} (куки: {'есть' if music.cookies else 'нет'})")
    found = await music.search(query)
    if not found:
        print("Ничего не нашлось. Смотрите предупреждения выше.")
        return
    for i, c in enumerate(found, 1):
        print(f"{i}. [{c['id'][:2]}] {c['performer']} - {c['title']} {fmt_duration(c['duration'])}")
    try:
        dl = await music.download(found[0])
    except MusicError as exc:
        print(f"YouTube: скачать не получилось: {exc}")
        if not music.youtube_blocked():
            return
        print("Пробую SoundCloud, как это сделает бот:")
        sc = await music.search_soundcloud(query)
        if not sc:
            print("На SoundCloud ничего не нашлось.")
            return
        print(f"SoundCloud: {sc[0]['performer']} - {sc[0]['title']} {fmt_duration(sc[0]['duration'])}")
        try:
            dl = await music.download(sc[0])
        except MusicError as exc2:
            print(f"SoundCloud: скачать не получилось: {exc2}")
            return
    print(f"Скачано: {dl.path}, {os.path.getsize(dl.path) // 1024} КБ, обложка: {'да' if dl.thumb else 'нет'}")
    cleanup(dl.path)
    print("Всё работает.")


if __name__ == "__main__":
    asyncio.run(main(" ".join(sys.argv[1:]) or "низнайк асха"))
