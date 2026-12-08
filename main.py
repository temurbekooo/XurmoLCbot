"""LingoBot: bot + server. index.html va words.json shu papkada bo'lishi kerak."""
from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from zoneinfo import ZoneInfo
from dotenv import load_dotenv
import json
import random
from typing import Any
import hashlib
import hmac
import time
from urllib.parse import parse_qsl
from datetime import date, datetime, timedelta
import aiosqlite
from fastapi import Depends, FastAPI, Header, HTTPException, Query
from fastapi.responses import HTMLResponse
from pydantic import BaseModel, Field
from html import escape
from aiogram import F, Router
from aiogram.filters import Command, CommandStart
from aiogram.types import CallbackQuery, InlineKeyboardMarkup, Message, WebAppInfo
from aiogram.utils.keyboard import InlineKeyboardBuilder
import asyncio
import contextlib
import logging
import uvicorn
from aiogram import Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.types import BotCommand, MenuButtonWebApp, WebAppInfo

# ===== config =====
BASE_DIR = Path(__file__).resolve().parent
load_dotenv(BASE_DIR / ".env")


@dataclass(frozen=True)
class Settings:
    bot_token: str
    webapp_url: str
    host: str
    port: int
    timezone: ZoneInfo
    db_path: Path
    words_path: Path
    webapp_dir: Path
    debug_user_id: int | None


def load_settings() -> Settings:
    token = os.getenv("BOT_TOKEN", "").strip()
    if not token:
        raise RuntimeError(".env faylida BOT_TOKEN ko'rsatilmagan")

    webapp_url = (os.getenv("WEBAPP_URL") or os.getenv("RENDER_EXTERNAL_URL") or "").strip().rstrip("/")
    if not webapp_url.startswith("https://"):
        raise RuntimeError("WEBAPP_URL https:// bilan boshlanishi shart (Telegram talabi)")

    db_path = Path(os.getenv("DB_PATH", "data/lingo.db"))
    if not db_path.is_absolute():
        db_path = BASE_DIR / db_path

    debug_raw = os.getenv("DEBUG_USER_ID", "").strip()
    return Settings(
        bot_token=token,
        webapp_url=webapp_url,
        host=os.getenv("HOST", "0.0.0.0"),
        port=int(os.getenv("PORT", "8000")),
        timezone=ZoneInfo(os.getenv("TIMEZONE", "Asia/Tashkent")),
        db_path=db_path,
        words_path=BASE_DIR / "data" / "words.json",
        webapp_dir=BASE_DIR / "webapp",
        debug_user_id=int(debug_raw) if debug_raw else None,
    )


# ===== data =====
LANGUAGES: dict[str, dict[str, str]] = {
    "en": {"name": "Ingliz tili", "flag": "🇬🇧", "speech": "en-US"},
    "ru": {"name": "Rus tili", "flag": "🇷🇺", "speech": "ru-RU"},
    "tr": {"name": "Turk tili", "flag": "🇹🇷", "speech": "tr-TR"},
}


class WordBank:
    """data/words.json dagi so'zlarni xotirada saqlaydi."""

    def __init__(self, path: Path) -> None:
        raw = json.loads((BASE_DIR / "words.json").read_text(encoding="utf-8"))
        self._by_lang: dict[str, list[dict[str, Any]]] = {}
        self._index: dict[str, dict[str, Any]] = {}
        for lang in LANGUAGES:
            items: list[dict[str, Any]] = []
            for item in raw.get(lang, []):
                if item["id"] in self._index:
                    raise ValueError(f"Takrorlangan so'z id: {item['id']}")
                entry = {**item, "lang": lang}
                items.append(entry)
                self._index[entry["id"]] = entry
            self._by_lang[lang] = items

    def ids(self, lang: str) -> list[str]:
        return [w["id"] for w in self._by_lang[lang]]

    def all(self, lang: str) -> list[dict[str, Any]]:
        return [
            {k: w[k] for k in ("id", "word", "uz", "example")} for w in self._by_lang[lang]
        ]

    def get(self, word_id: str) -> dict[str, Any] | None:
        return self._index.get(word_id)

    def totals(self) -> dict[str, int]:
        return {lang: len(items) for lang, items in self._by_lang.items()}

    def random_word(self, lang: str) -> dict[str, Any]:
        return random.choice(self._by_lang[lang])

    def make_card(self, word_id: str, is_new: bool) -> dict[str, Any]:
        w = self._index[word_id]
        pool = sorted({x["uz"] for x in self._by_lang[w["lang"]] if x["uz"] != w["uz"]})
        options = random.sample(pool, k=min(3, len(pool))) + [w["uz"]]
        random.shuffle(options)
        return {
            "id": w["id"],
            "word": w["word"],
            "uz": w["uz"],
            "example": w["example"],
            "options": options,
            "is_new": is_new,
        }


# ===== security =====
def verify_init_data(init_data: str, bot_token: str, max_age: int = 86400) -> dict[str, Any] | None:
    """Telegram WebApp initData ni tekshiradi. To'g'ri bo'lsa user dict, aks holda None."""
    try:
        pairs = dict(parse_qsl(init_data, keep_blank_values=True, strict_parsing=True))
    except ValueError:
        return None

    received_hash = pairs.pop("hash", None)
    if not received_hash:
        return None

    check_string = "\n".join(f"{k}={v}" for k, v in sorted(pairs.items()))
    secret = hmac.new(b"WebAppData", bot_token.encode(), hashlib.sha256).digest()
    expected = hmac.new(secret, check_string.encode(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected, received_hash):
        return None

    try:
        if time.time() - int(pairs.get("auth_date", "0")) > max_age:
            return None
        user = json.loads(pairs["user"])
        int(user["id"])
    except (KeyError, ValueError, TypeError, json.JSONDecodeError):
        return None
    return user


# ===== db =====
# Leitner tizimi: quti raqami oshgan sari so'z kamroq takrorlanadi (kunlarda).
INTERVALS = (0, 1, 2, 4, 8, 16, 32)
MAX_BOX = len(INTERVALS) - 1
LEARNED_BOX = 3
XP_PER_CORRECT = 10

SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    user_id     INTEGER PRIMARY KEY,
    first_name  TEXT NOT NULL DEFAULT '',
    active_lang TEXT,
    created_at  TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS user_langs (
    user_id     INTEGER NOT NULL,
    lang        TEXT NOT NULL,
    xp          INTEGER NOT NULL DEFAULT 0,
    streak      INTEGER NOT NULL DEFAULT 0,
    last_active TEXT,
    PRIMARY KEY (user_id, lang)
);
CREATE TABLE IF NOT EXISTS progress (
    user_id     INTEGER NOT NULL,
    word_id     TEXT NOT NULL,
    lang        TEXT NOT NULL,
    box         INTEGER NOT NULL DEFAULT 0,
    due         TEXT NOT NULL,
    right_count INTEGER NOT NULL DEFAULT 0,
    wrong_count INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (user_id, word_id)
);
CREATE INDEX IF NOT EXISTS idx_progress_due ON progress (user_id, lang, due);
"""


class Database:
    def __init__(self, path: Path, tz: ZoneInfo) -> None:
        self._path = path
        self._tz = tz

    def _connect(self) -> aiosqlite.Connection:
        return aiosqlite.connect(self._path)

    def _today(self) -> date:
        return datetime.now(self._tz).date()

    async def init(self) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        async with self._connect() as conn:
            await conn.execute("PRAGMA journal_mode=WAL")
            await conn.executescript(SCHEMA)
            await conn.commit()

    # ---- foydalanuvchi ----
    async def upsert_user(self, user_id: int, first_name: str) -> None:
        async with self._connect() as conn:
            await conn.execute(
                "INSERT INTO users (user_id, first_name, created_at) VALUES (?, ?, ?) "
                "ON CONFLICT(user_id) DO UPDATE SET first_name = excluded.first_name",
                (user_id, first_name, datetime.now(self._tz).isoformat()),
            )
            await conn.commit()

    async def get_active_lang(self, user_id: int) -> str | None:
        async with self._connect() as conn:
            async with conn.execute("SELECT active_lang FROM users WHERE user_id = ?", (user_id,)) as cur:
                row = await cur.fetchone()
        return row[0] if row else None

    async def set_active_lang(self, user_id: int, lang: str) -> None:
        async with self._connect() as conn:
            await conn.execute("UPDATE users SET active_lang = ? WHERE user_id = ?", (lang, user_id))
            await conn.execute(
                "INSERT OR IGNORE INTO user_langs (user_id, lang) VALUES (?, ?)", (user_id, lang)
            )
            await conn.commit()

    # ---- statistika ----
    async def get_stats(self, user_id: int, totals: dict[str, int]) -> dict[str, dict[str, int]]:
        today = self._today()
        today_s = today.isoformat()
        yesterday_s = (today - timedelta(days=1)).isoformat()
        result = {
            lang: {"xp": 0, "streak": 0, "learned": 0, "due": 0, "total": total}
            for lang, total in totals.items()
        }
        async with self._connect() as conn:
            async with conn.execute(
                "SELECT lang, xp, streak, last_active FROM user_langs WHERE user_id = ?", (user_id,)
            ) as cur:
                async for lang, xp, streak, last in cur:
                    if lang in result:
                        result[lang]["xp"] = xp
                        result[lang]["streak"] = streak if last in (today_s, yesterday_s) else 0
            async with conn.execute(
                "SELECT lang, COALESCE(SUM(box >= ?), 0), COALESCE(SUM(due <= ?), 0) "
                "FROM progress WHERE user_id = ? GROUP BY lang",
                (LEARNED_BOX, today_s, user_id),
            ) as cur:
                async for lang, learned, due in cur:
                    if lang in result:
                        result[lang]["learned"] = learned
                        result[lang]["due"] = due
        return result

    # ---- mashq ----
    async def pick_session(
        self, user_id: int, lang: str, word_ids: list[str], size: int
    ) -> list[tuple[str, bool]]:
        """Avval takrorlash vaqti kelgan so'zlar, keyin yangilari. (word_id, is_new)."""
        today_s = self._today().isoformat()
        valid = set(word_ids)
        async with self._connect() as conn:
            async with conn.execute(
                "SELECT word_id, due FROM progress WHERE user_id = ? AND lang = ? ORDER BY due, box",
                (user_id, lang),
            ) as cur:
                seen = {wid: due async for wid, due in cur if wid in valid}

        picked = [(wid, False) for wid, due in seen.items() if due <= today_s][:size]
        if len(picked) < size:
            fresh = [wid for wid in word_ids if wid not in seen][: size - len(picked)]
            picked += [(wid, True) for wid in fresh]
        return picked

    async def record_answer(self, user_id: int, lang: str, word_id: str, correct: bool) -> dict[str, int]:
        today = self._today()
        today_s, yesterday_s = today.isoformat(), (today - timedelta(days=1)).isoformat()

        async with self._connect() as conn:
            async with conn.execute(
                "SELECT box FROM progress WHERE user_id = ? AND word_id = ?", (user_id, word_id)
            ) as cur:
                row = await cur.fetchone()
            box = min(row[0] + 1, MAX_BOX) if (row and correct) else (1 if correct else 0)
            due = (today + timedelta(days=INTERVALS[box])).isoformat()
            await conn.execute(
                "INSERT INTO progress (user_id, word_id, lang, box, due, right_count, wrong_count) "
                "VALUES (?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(user_id, word_id) DO UPDATE SET box = excluded.box, due = excluded.due, "
                "right_count = progress.right_count + excluded.right_count, "
                "wrong_count = progress.wrong_count + excluded.wrong_count",
                (user_id, word_id, lang, box, due, int(correct), int(not correct)),
            )

            async with conn.execute(
                "SELECT xp, streak, last_active FROM user_langs WHERE user_id = ? AND lang = ?",
                (user_id, lang),
            ) as cur:
                row = await cur.fetchone()
            xp, streak, last = row if row else (0, 0, None)
            if last != today_s:
                streak = streak + 1 if last == yesterday_s else 1
            gained = XP_PER_CORRECT if correct else 0
            xp += gained
            await conn.execute(
                "INSERT INTO user_langs (user_id, lang, xp, streak, last_active) VALUES (?, ?, ?, ?, ?) "
                "ON CONFLICT(user_id, lang) DO UPDATE SET xp = excluded.xp, "
                "streak = excluded.streak, last_active = excluded.last_active",
                (user_id, lang, xp, streak, today_s),
            )
            await conn.commit()
        return {"xp": xp, "streak": streak, "gained": gained, "box": box}


# ===== api =====
class LangBody(BaseModel):
    lang: str


class AnswerBody(BaseModel):
    lang: str
    word_id: str = Field(min_length=1, max_length=40)
    correct: bool


def _check_lang(lang: str) -> str:
    if lang not in LANGUAGES:
        raise HTTPException(status_code=404, detail="Noma'lum til")
    return lang


def create_app(settings: Settings, db: Database, words: WordBank) -> FastAPI:
    app = FastAPI(title="LingoBot", docs_url=None, redoc_url=None, openapi_url=None)

    async def current_user(x_init_data: str | None = Header(default=None)) -> dict[str, Any]:
        if x_init_data:
            user = verify_init_data(x_init_data, settings.bot_token)
            if user is None:
                raise HTTPException(status_code=401, detail="Telegram ma'lumoti yaroqsiz")
        elif settings.debug_user_id is not None:
            user = {"id": settings.debug_user_id, "first_name": "Sinov"}
        else:
            raise HTTPException(status_code=401, detail="Ilovani Telegram ichida oching")
        await db.upsert_user(int(user["id"]), str(user.get("first_name", "")))
        return user

    @app.get("/health")
    async def health() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/")
    async def index() -> HTMLResponse:
        return HTMLResponse((BASE_DIR / "index.html").read_text(encoding="utf-8"), headers={"Cache-Control": "no-store"})

    @app.get("/api/me")
    async def me(user: dict = Depends(current_user)) -> dict[str, Any]:
        uid = int(user["id"])
        stats = await db.get_stats(uid, words.totals())
        active = await db.get_active_lang(uid) or next(iter(LANGUAGES))
        return {
            "user": {"id": uid, "first_name": user.get("first_name", "")},
            "active_lang": active,
            "languages": [{"code": c, **meta, **stats[c]} for c, meta in LANGUAGES.items()],
        }

    @app.post("/api/lang")
    async def set_lang(body: LangBody, user: dict = Depends(current_user)) -> dict[str, str]:
        await db.set_active_lang(int(user["id"]), _check_lang(body.lang))
        return {"lang": body.lang}

    @app.get("/api/words")
    async def list_words(lang: str, user: dict = Depends(current_user)) -> dict[str, Any]:
        return {"words": words.all(_check_lang(lang))}

    @app.get("/api/session")
    async def session(
        lang: str, size: int = Query(10, ge=1, le=30), user: dict = Depends(current_user)
    ) -> dict[str, Any]:
        _check_lang(lang)
        picked = await db.pick_session(int(user["id"]), lang, words.ids(lang), size)
        return {"cards": [words.make_card(wid, is_new) for wid, is_new in picked]}

    @app.post("/api/answer")
    async def answer(body: AnswerBody, user: dict = Depends(current_user)) -> dict[str, int]:
        _check_lang(body.lang)
        word = words.get(body.word_id)
        if word is None or word["lang"] != body.lang:
            raise HTTPException(status_code=404, detail="So'z topilmadi")
        return await db.record_answer(int(user["id"]), body.lang, body.word_id, body.correct)

    return app


# ===== bot =====
WELCOME_NEW = (
    "Salom, <b>{name}</b>! 👋\n\n"
    "Men bilan ingliz, rus va turk tillarini o'rganasiz: so'z kartochkalari, testlar "
    "va aqlli takrorlash.\n\nQaysi tilni o'rganmoqchisiz?"
)


def build_router(settings: Settings, db: Database, words: WordBank) -> Router:
    router = Router(name="main")

    def lang_keyboard() -> InlineKeyboardMarkup:
        kb = InlineKeyboardBuilder()
        for code, meta in LANGUAGES.items():
            kb.button(text=f"{meta['flag']} {meta['name']}", callback_data=f"lang:{code}")
        kb.adjust(1)
        return kb.as_markup()

    def menu_keyboard() -> InlineKeyboardMarkup:
        kb = InlineKeyboardBuilder()
        kb.button(text="📚 Darsni boshlash", web_app=WebAppInfo(url=settings.webapp_url))
        kb.button(text="🌍 Tilni almashtirish", callback_data="change_lang")
        kb.adjust(1)
        return kb.as_markup()

    @router.message(CommandStart())
    async def on_start(message: Message) -> None:
        user = message.from_user
        if user is None:
            return
        await db.upsert_user(user.id, user.first_name or "")
        name = escape(user.first_name or "do'st")
        if await db.get_active_lang(user.id):
            await message.answer(f"Qaytganingiz bilan, <b>{name}</b>! 🎉", reply_markup=menu_keyboard())
        else:
            await message.answer(WELCOME_NEW.format(name=name), reply_markup=lang_keyboard())

    @router.message(Command("lang"))
    async def on_lang_cmd(message: Message) -> None:
        await message.answer("Qaysi tilni o'rganamiz?", reply_markup=lang_keyboard())

    @router.callback_query(F.data == "change_lang")
    async def on_change_lang(call: CallbackQuery) -> None:
        await call.answer()
        if isinstance(call.message, Message):
            await call.message.edit_text("Qaysi tilni o'rganamiz?", reply_markup=lang_keyboard())

    @router.callback_query(F.data.startswith("lang:"))
    async def on_pick_lang(call: CallbackQuery) -> None:
        code = (call.data or "").split(":", 1)[-1]
        if code not in LANGUAGES:
            await call.answer("Noma'lum til", show_alert=True)
            return
        await db.upsert_user(call.from_user.id, call.from_user.first_name or "")
        await db.set_active_lang(call.from_user.id, code)
        meta = LANGUAGES[code]
        await call.answer()
        if isinstance(call.message, Message):
            await call.message.edit_text(
                f"{meta['flag']} <b>{meta['name']}</b> tanlandi.\nDarsni boshlaymizmi?",
                reply_markup=menu_keyboard(),
            )

    @router.message(Command("word"))
    async def on_word(message: Message) -> None:
        user = message.from_user
        if user is None:
            return
        lang = await db.get_active_lang(user.id)
        if not lang:
            await message.answer("Avval tilni tanlang:", reply_markup=lang_keyboard())
            return
        w = words.random_word(lang)
        await message.answer(
            f"{LANGUAGES[lang]['flag']} <b>{escape(w['word'])}</b> — {escape(w['uz'])}\n"
            f"<i>{escape(w['example'])}</i>",
            reply_markup=menu_keyboard(),
        )

    @router.message(Command("stats"))
    async def on_stats(message: Message) -> None:
        user = message.from_user
        if user is None:
            return
        stats = await db.get_stats(user.id, words.totals())
        lines = ["<b>Natijalaringiz</b>"]
        for code, meta in LANGUAGES.items():
            s = stats[code]
            lines.append(
                f"\n{meta['flag']} {meta['name']}\n"
                f"🔥 {s['streak']} kun  ⭐ {s['xp']}  📖 {s['learned']}/{s['total']} so'z"
            )
        await message.answer("\n".join(lines), reply_markup=menu_keyboard())

    @router.message(Command("help"))
    async def on_help(message: Message) -> None:
        await message.answer(
            "/start — boshlash\n/lang — tilni almashtirish\n/word — tasodifiy so'z\n"
            "/stats — natijalar\n\nDars uchun «📚 Darsni boshlash» tugmasini bosing."
        )

    return router


# ===== main =====
log = logging.getLogger("lingobot")


async def run() -> None:
    settings = load_settings()
    db = Database(settings.db_path, settings.timezone)
    await db.init()
    words = WordBank(settings.words_path)

    bot = Bot(settings.bot_token, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
    dp = Dispatcher()
    dp.include_router(build_router(settings, db, words))

    server = uvicorn.Server(
        uvicorn.Config(create_app(settings, db, words), host=settings.host, port=settings.port, log_level="info")
    )

    await bot.set_my_commands(
        [
            BotCommand(command="start", description="Boshlash"),
            BotCommand(command="lang", description="Tilni almashtirish"),
            BotCommand(command="word", description="Tasodifiy so'z"),
            BotCommand(command="stats", description="Natijalarim"),
            BotCommand(command="help", description="Yordam"),
        ]
    )
    await bot.set_chat_menu_button(
        menu_button=MenuButtonWebApp(text="📚 Dars", web_app=WebAppInfo(url=settings.webapp_url))
    )
    await bot.delete_webhook(drop_pending_updates=True)

    api_task = asyncio.create_task(server.serve(), name="api")
    bot_task = asyncio.create_task(dp.start_polling(bot, handle_signals=False), name="bot")
    try:
        done, _ = await asyncio.wait({api_task, bot_task}, return_when=asyncio.FIRST_COMPLETED)
        for task in done:
            task.result()  # xatolik bo'lsa shu yerda ko'tariladi
    finally:
        server.should_exit = True
        with contextlib.suppress(RuntimeError):
            await dp.stop_polling()
        await asyncio.gather(api_task, bot_task, return_exceptions=True)
        await bot.session.close()


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    try:
        asyncio.run(run())
    except KeyboardInterrupt:
        log.info("To'xtatildi")


if __name__ == "__main__":
    main()
