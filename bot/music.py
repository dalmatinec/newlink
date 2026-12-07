"""Поиск и загрузка треков через yt-dlp: YouTube основной, SoundCloud запасной.

Всё, что делает yt-dlp, идёт в отдельном потоке, чтобы бот не замирал, а одновременных загрузок не больше
DOWNLOADS (по умолчанию 2), остальные ждут.
"""

from __future__ import annotations

import asyncio
import glob
import logging
import os
import re
import shutil
import subprocess
import sys
import time
from dataclasses import dataclass

log = logging.getLogger(__name__)

MAX_BYTES = 49 * 1024 * 1024      # ботам Telegram разрешает файлы до 50 МБ

BAD_WORDS = ("live", "концерт", "karaoke", "караоке", "cover", "кавер", "remix", "ремикс", "slowed", "speed up",
             "sped up", "reverb", "8d", "nightcore", "instrumental", "минус", "1 hour", "1 час", "mix 20", "сборник",
             "full album", "альбом целиком", "tutorial", "reaction", "реакция", "разбор")
_JUNK = re.compile(r"[\(\[](?:[^\)\]]*?(?:official|lyric|lyrics|video|audio|клип|премьера|mood video|visualizer|"
                   r"hd|hq|4k|текст|караоке)[^\)\]]*)[\)\]]", re.I)


class MusicError(Exception):
    pass


class _QuietLogger:
    """yt-dlp печатает ошибки сам даже в тихом режиме; отправляем их в наш лог на уровне debug."""
    def debug(self, msg: str) -> None:
        log.debug(msg)

    info = warning = error = debug


@dataclass
class Downloaded:
    path: str
    thumb: str | None
    title: str
    performer: str
    duration: int


def deno_path() -> str | None:
    """deno ставится pip-пакетом в .venv/bin, которой нет в PATH сервиса, поэтому ищем и там."""
    local = os.path.join(os.path.dirname(sys.executable), "deno")
    return local if os.path.exists(local) else shutil.which("deno")


class Music:
    def __init__(self, tmp_dir: str, cookies: str | None = None, max_minutes: int = 15, downloads: int = 2):
        self.tmp = tmp_dir
        self.cookies = cookies
        self.max_seconds = max_minutes * 60
        self._downloads = downloads
        self._sem: asyncio.Semaphore | None = None
        self.yt_blocked_until = 0.0     # YouTube попросил войти: какое-то время ищем сразу на SoundCloud
        self.block_news = False          # владельцам ещё не сообщили о блокировке
        self.block_reason = ""

    def youtube_blocked(self) -> bool:
        return time.time() < self.yt_blocked_until

    def has_cookies(self) -> bool:
        return bool(self.cookies and os.path.exists(self.cookies))

    @property
    def sem(self) -> asyncio.Semaphore:
        if self._sem is None:
            self._sem = asyncio.Semaphore(self._downloads)
        return self._sem

    def _opts(self, **extra) -> dict:
        opts = {"quiet": True, "no_warnings": True, "noplaylist": True, "socket_timeout": 20,
                "noprogress": True, "retries": 2, "logger": _QuietLogger()}
        if self.cookies and os.path.exists(self.cookies):
            opts["cookiefile"] = self.cookies
        deno = deno_path()
        if deno:
            opts["js_runtimes"] = {"deno": {"path": deno}}
        opts.update(extra)
        return opts

    # ---------- поиск ----------

    async def search(self, query: str, limit: int = 6) -> list[dict]:
        """До limit вариантов, лучший первым. Если YouTube недоступен или пуст, ищем на SoundCloud."""
        found = []
        if not self.youtube_blocked():
            try:
                found = await asyncio.to_thread(self._search_youtube, query)
            except Exception as exc:
                log.warning("YouTube поиск не удался: %s", _short(exc))
        ranked = rank(found, query, self.max_seconds)[:limit]
        return ranked or await self.search_soundcloud(query, limit)

    async def search_soundcloud(self, query: str, limit: int = 6) -> list[dict]:
        try:
            found = await asyncio.to_thread(self._search_soundcloud, query)
        except Exception as exc:
            log.warning("SoundCloud поиск не удался: %s", _short(exc))
            return []
        return rank(found, query, self.max_seconds)[:limit]

    def _search_youtube(self, query: str) -> list[dict]:
        import yt_dlp
        with yt_dlp.YoutubeDL(self._opts(extract_flat="in_playlist", skip_download=True)) as ydl:
            info = ydl.extract_info(f"ytsearch12:{query}", download=False) or {}
        out = []
        for e in info.get("entries") or []:
            if not e or not e.get("id") or e.get("live_status") in ("is_live", "is_upcoming"):
                continue
            out.append({"id": "yt:" + e["id"], "url": f"https://www.youtube.com/watch?v={e['id']}",
                        "raw_title": e.get("title") or "", "uploader": e.get("channel") or e.get("uploader") or "",
                        "duration": int(e.get("duration") or 0)})
        return out

    def _search_soundcloud(self, query: str) -> list[dict]:
        import yt_dlp
        # ignoreerrors: один трек с DRM не должен ломать весь поиск
        with yt_dlp.YoutubeDL(self._opts(skip_download=True, ignoreerrors=True)) as ydl:
            info = ydl.extract_info(f"scsearch8:{query}", download=False) or {}
        out = []
        for e in info.get("entries") or []:
            if not e or not e.get("id"):
                continue
            out.append({"id": f"sc:{e['id']}", "url": e.get("webpage_url") or e.get("url"),
                        "raw_title": e.get("title") or "", "uploader": e.get("uploader") or "",
                        "duration": int(e.get("duration") or 0)})
        return out

    # ---------- загрузка ----------

    async def download(self, cand: dict) -> Downloaded:
        async with self.sem:
            return await asyncio.to_thread(self._download, cand)

    def _download(self, cand: dict) -> Downloaded:
        import yt_dlp
        base = os.path.join(self.tmp, re.sub(r"\W", "_", cand["id"]))
        opts = self._opts(
            format="bestaudio[ext=m4a]/bestaudio/best",
            outtmpl=base + ".%(ext)s",
            writethumbnail=True,
            max_filesize=MAX_BYTES,
            postprocessors=[
                {"key": "FFmpegExtractAudio", "preferredcodec": "m4a"},
                {"key": "FFmpegThumbnailsConvertor", "format": "jpg"},
            ],
        )
        try:
            with yt_dlp.YoutubeDL(opts) as ydl:
                ydl.extract_info(cand["url"], download=True)
        except Exception as exc:
            cleanup(base)
            reason = _short(exc)
            if cand["id"].startswith("yt:") and reason.startswith("YouTube "):
                if not self.youtube_blocked():
                    self.block_news = True
                    self.block_reason = reason
                self.yt_blocked_until = time.time() + 1800
                log.warning("%s. 30 минут ищу на SoundCloud", reason)
            raise MusicError(reason) from exc
        audio = next((p for p in glob.glob(base + ".*") if p.endswith((".m4a", ".mp3"))), None)
        if not audio or os.path.getsize(audio) > MAX_BYTES:
            cleanup(base)
            raise MusicError("файл не скачался или больше 50 МБ")
        jpg = next((p for p in glob.glob(base + ".*") if p.endswith(".jpg")), None)
        return Downloaded(audio, make_thumb(jpg), cand["title"], cand["performer"], cand["duration"])


# ---------- выбор лучшего варианта ----------

def clean(raw_title: str, uploader: str) -> tuple[str, str]:
    """(исполнитель, название) из заголовка ролика."""
    title = _JUNK.sub("", raw_title)
    title = re.sub(r"\s+", " ", title).strip(" -|")
    if uploader.endswith(" - Topic"):
        return uploader[:-8].strip(), title
    for sep in (" - ", " – ", " — ", " | "):
        if sep in title:
            artist, name = title.split(sep, 1)
            return artist.strip(), name.strip()
    return uploader.replace("VEVO", "").strip(), title


def rank(found: list[dict], query: str, max_seconds: int) -> list[dict]:
    q = query.lower()
    scored = []
    for i, c in enumerate(found):
        d = c.get("duration") or 0
        if d > max_seconds:
            continue
        low = c["raw_title"].lower()
        score = -i * 0.4                           # порядок самого поиска тоже важен
        if c["uploader"].endswith(" - Topic"):
            score += 3
        if "official audio" in low or "audio" in low:
            score += 1.5
        if any(w in low and w not in q for w in BAD_WORDS):
            score -= 4
        if d and d < 60:
            score -= 4                            # отрывки, превью
        if c["id"].startswith("sc:") and 25 <= d <= 31:
            score -= 6                            # 30-секундные превью SoundCloud
        performer, title = clean(c["raw_title"], c["uploader"])
        scored.append((score, {**c, "performer": performer[:64], "title": title[:64] or "Трек"}))
    scored.sort(key=lambda x: -x[0])
    return [c for _, c in scored]


# ---------- файлы ----------

def make_thumb(jpg: str | None) -> str | None:
    """Обложка для Telegram: JPEG не больше 320 px."""
    if not jpg:
        return None
    out = jpg[:-4] + "_t.jpg"
    try:
        subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-i", jpg, "-vf",
                        "scale=320:320:force_original_aspect_ratio=increase,crop=320:320", "-q:v", "5", out],
                       check=True, timeout=30)
        return out
    except Exception:
        return None


def cleanup(base_or_path: str) -> None:
    base = re.sub(r"(_t)?\.(m4a|mp3|jpg|webm|webp|png|part)$", "", base_or_path)
    for p in glob.glob(base + ".*") + glob.glob(base + "_t.jpg"):
        try:
            os.remove(p)
        except OSError:
            pass


def fmt_duration(seconds: int) -> str:
    return f"{seconds // 60}:{seconds % 60:02d}" if seconds else ""


def _short(exc: Exception) -> str:
    text = str(exc).replace("\n", " ")
    if "Sign in to confirm" in text or "not a bot" in text:
        return "YouTube просит войти в аккаунт: нужны куки"
    if "Requested format is not available" in text:
        return ("YouTube не отдал звук: нет JS-движка deno" if not deno_path()
                else "YouTube не отдал звук: возможно, устарели куки или yt-dlp")
    return text[:200]
