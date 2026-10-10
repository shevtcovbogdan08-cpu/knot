import hashlib
import hmac
import json
import logging
import os
from urllib.parse import parse_qsl

import aiosqlite
from aiogram import Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.filters import CommandStart, Command
from aiogram.types import (
    Message, InlineKeyboardMarkup, InlineKeyboardButton,
    WebAppInfo, MenuButtonWebApp,
)
from aiogram.webhook.aiohttp_server import SimpleRequestHandler, setup_application
from aiohttp import web

# ============ НАСТРОЙКИ ============
BOT_TOKEN = os.getenv("BOT_TOKEN", "")
WEBAPP_URL = os.getenv("WEBAPP_URL", "")
WEBHOOK_PATH = "/webhook"
WEBHOOK_SECRET = os.getenv("WEBHOOK_SECRET", "knot-secret-2026")
PORT = int(os.getenv("PORT", 3000))
DB_PATH = "knot.db"

if not BOT_TOKEN:
    raise RuntimeError("BOT_TOKEN не задан")

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
)

bot = Bot(token=BOT_TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
dp = Dispatcher()


# ============ AUTH ============
def verify_init_data(init_data: str, bot_token: str) -> dict | None:
    if not init_data:
        return None
    try:
        parsed = dict(parse_qsl(init_data, strict_parsing=True))
    except ValueError:
        return None
    received_hash = parsed.pop("hash", None)
    if not received_hash:
        return None
    data_check = "\n".join(f"{k}={v}" for k, v in sorted(parsed.items()))
    secret = hmac.new(b"WebAppData", bot_token.encode(), hashlib.sha256).digest()
    calc = hmac.new(secret, data_check.encode(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(calc, received_hash):
        return None
    return parsed


# ============ DB ============
async def init_db():
    async with aiosqlite.connect(DB_PATH) as db:
        await db.executescript("""
        CREATE TABLE IF NOT EXISTS users (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            tg_id INTEGER UNIQUE NOT NULL,
            username TEXT,
            first_name TEXT,
            last_name TEXT,
            photo_url TEXT,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );
        CREATE TABLE IF NOT EXISTS posts (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            text TEXT NOT NULL,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );
        CREATE TABLE IF NOT EXISTS likes (
            user_id INTEGER NOT NULL,
            post_id INTEGER NOT NULL,
            PRIMARY KEY (user_id, post_id)
        );
        """)
        await db.commit()


async def get_or_create_user(tg_id, username, first_name, last_name, photo_url):
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        cur = await db.execute("SELECT * FROM users WHERE tg_id = ?", (tg_id,))
        row = await cur.fetchone()
        if row:
            return dict(row)
        cur = await db.execute(
            "INSERT INTO users (tg_id, username, first_name, last_name, photo_url) VALUES (?,?,?,?,?)",
            (tg_id, username, first_name, last_name, photo_url),
        )
        await db.commit()
        cur = await db.execute("SELECT * FROM users WHERE id = ?", (cur.lastrowid,))
        return dict(await cur.fetchone())


async def create_post(user_id, text):
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        cur = await db.execute(
            "INSERT INTO posts (user_id, text) VALUES (?, ?)", (user_id, text)
        )
        await db.commit()
        cur = await db.execute("SELECT * FROM posts WHERE id = ?", (cur.lastrowid,))
        return dict(await cur.fetchone())


async def get_feed(limit=50, offset=0, current_user_id=0):
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        cur = await db.execute("""
            SELECT p.id, p.text, p.created_at,
                   u.id as user_id, u.tg_id, u.username, u.first_name, u.last_name, u.photo_url,
                   (SELECT COUNT(*) FROM likes WHERE post_id = p.id) AS likes_count,
                   EXISTS(SELECT 1 FROM likes WHERE post_id = p.id AND user_id = ?) AS liked_by_me
            FROM posts p JOIN users u ON u.id = p.user_id
            ORDER BY p.created_at DESC LIMIT ? OFFSET ?
        """, (current_user_id, limit, offset))
        return [dict(r) for r in await cur.fetchall()]


async def get_user_posts(user_id):
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        cur = await db.execute("""
            SELECT p.id, p.text, p.created_at,
                   (SELECT COUNT(*) FROM likes WHERE post_id = p.id) AS likes_count
            FROM posts p WHERE p.user_id = ?
            ORDER BY p.created_at DESC
        """, (user_id,))
        return [dict(r) for r in await cur.fetchall()]


async def toggle_like(user_id, post_id):
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute(
            "SELECT 1 FROM likes WHERE user_id = ? AND post_id = ?",
            (user_id, post_id),
        )
        exists = await cur.fetchone()
        if exists:
            await db.execute(
                "DELETE FROM likes WHERE user_id = ? AND post_id = ?",
                (user_id, post_id),
            )
            liked = False
        else:
            await db.execute(
                "INSERT INTO likes (user_id, post_id) VALUES (?, ?)",
                (user_id, post_id),
            )
            liked = True
        await db.commit()
        cur = await db.execute(
            "SELECT COUNT(*) FROM likes WHERE post_id = ?", (post_id,)
        )
        count = (await cur.fetchone())[0]
        return {"liked": liked, "count": count}


# ============ API HELPERS ============
def jr(data, status=200):
    return web.json_response(data, status=status, dumps=lambda x: json.dumps(x, ensure_ascii=False))


async def current_user(request):
    init_data = request.headers.get("X-Init-Data", "")
    parsed = verify_init_data(init_data, BOT_TOKEN)
    if not parsed:
        return None
    user_json = parsed.get("user")
    if not user_json:
        return None
    u = json.loads(user_json)
    return await get_or_create_user(
        u["id"], u.get("username", ""), u.get("first_name", ""),
        u.get("last_name", ""), u.get("photo_url", ""),
    )


# ============ API ROUTES ============
async def api_me(request):
    user = await current_user(request)
    if not user:
        return jr({"error": "unauthorized"}, 401)
    return jr({"user": user})


async def api_feed(request):
    user = await current_user(request)
    if not user:
        return jr({"error": "unauthorized"}, 401)
    return jr({"posts": await get_feed(current_user_id=user["id"])})


async def api_create_post(request):
    user = await current_user(request)
    if not user:
        return jr({"error": "unauthorized"}, 401)
    data = await request.json()
    text = (data.get("text") or "").strip()
    if not text or len(text) > 1000:
        return jr({"error": "text must be 1..1000 chars"}, 400)
    return jr({"post": await create_post(user["id"], text)})


async def api_like(request):
    user = await current_user(request)
    if not user:
        return jr({"error": "unauthorized"}, 401)
    try:
        post_id = int(request.match_info["post_id"])
    except (KeyError, ValueError):
        return jr({"error": "bad post id"}, 400)
    return jr(await toggle_like(user["id"], post_id))


async def api_my_posts(request):
    user = await current_user(request)
    if not user:
        return jr({"error": "unauthorized"}, 401)
    return jr({"posts": await get_user_posts(user["id"])})


# ============ BOT ============
def open_app_kb():
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="⚡️ Открыть Knot", web_app=WebAppInfo(url=WEBAPP_URL))
    ]])


@dp.message(CommandStart())
async def cmd_start(msg: Message):
    name = msg.from_user.first_name or "друг"
    await msg.answer(
        f"Привет, <b>{name}</b>! 👋\n\n"
        f"<b>⚡️ Knot</b> — твоя соцсеть в Telegram.\n"
        f"Пиши посты, читай других, ставь лайки.\n\n"
        f"Жми кнопку 👇",
        reply_markup=open_app_kb(),
    )


@dp.message(Command("help"))
async def cmd_help(msg: Message):
    await msg.answer(
        "<b>Команды:</b>\n"
        "• /start — открыть Knot\n"
        "• /help — справка\n"
        "• /about — о проекте"
    )


@dp.message(Command("about"))
async def cmd_about(msg: Message):
    await msg.answer(
        "⚡️ <b>Knot</b>\n<i>Tie your world together</i>\n\n"
        "Микроблог прямо в Telegram."
    )


# ============ WEBHOOK / APP ============
async def on_startup(app):
    await init_db()
    logging.info("🗄️ БД инициализирована")

    if not WEBAPP_URL:
        logging.warning("WEBAPP_URL пустой — webhook не установлен")
        return

    webhook_url = f"{WEBAPP_URL.rstrip('/')}{WEBHOOK_PATH}"
    await bot.set_webhook(
        url=webhook_url, secret_token=WEBHOOK_SECRET, drop_pending_updates=True
    )
    try:
        await bot.set_chat_menu_button(
            menu_button=MenuButtonWebApp(
                text="Открыть Knot", web_app=WebAppInfo(url=WEBAPP_URL)
            )
        )
    except Exception as e:
        logging.warning(f"menu button: {e}")

    me = await bot.get_me()
    logging.info(f"✅ Webhook установлен: {webhook_url}")
    logging.info(f"✅ Бот запущен: @{me.username}")


async def on_shutdown(app):
    await bot.delete_webhook()
    await bot.session.close()


def create_app():
    app = web.Application(client_max_size=1024 * 1024 * 5)

    handler = SimpleRequestHandler(dispatcher=dp, bot=bot, secret_token=WEBHOOK_SECRET)
    handler.register(app, path=WEBHOOK_PATH)
    setup_application(app, dp, bot=bot)

    app.router.add_get("/api/me", api_me)
    app.router.add_get("/api/feed", api_feed)
    app.router.add_post("/api/posts", api_create_post)
    app.router.add_post("/api/posts/{post_id}/like", api_like)
    app.router.add_get("/api/my-posts", api_my_posts)

    base_dir = os.path.dirname(os.path.abspath(__file__))
    public_dir = os.path.join(base_dir, "public")
    index_file = os.path.join(public_dir, "index.html")

    async def index(request):
        if not os.path.exists(index_file):
            return web.Response(text="index.html not found", status=404)
        return web.FileResponse(index_file)

    async def favicon(request):
        ico = os.path.join(public_dir, "favicon.ico")
        return web.FileResponse(ico) if os.path.exists(ico) else web.Response(status=204)

    app.router.add_get("/", index)
    app.router.add_get("/favicon.ico", favicon)
    if os.path.isdir(public_dir):
        app.router.add_static("/static/", path=public_dir, name="static")

    app.on_startup.append(on_startup)
    app.on_shutdown.append(on_shutdown)
    return app


if __name__ == "__main__":
    web.run_app(create_app(), host="0.0.0.0", port=PORT)
