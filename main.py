import hashlib
import hmac
import json
import logging
import os
import sqlite3
from urllib.parse import parse_qsl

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
def verify_init_data(init_data: str, bot_token: str):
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
def _conn():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def init_db():
    with _conn() as db:
        db.executescript("""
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
        CREATE TABLE IF NOT EXISTS comments (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            post_id INTEGER NOT NULL,
            text TEXT NOT NULL,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );
        CREATE TABLE IF NOT EXISTS follows (
            follower_id INTEGER NOT NULL,
            following_id INTEGER NOT NULL,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            PRIMARY KEY (follower_id, following_id)
        );
        """)


def get_or_create_user(tg_id, username, first_name, last_name, photo_url):
    with _conn() as db:
        cur = db.execute("SELECT * FROM users WHERE tg_id = ?", (tg_id,))
        row = cur.fetchone()
        if row:
            return dict(row)
        cur = db.execute(
            "INSERT INTO users (tg_id, username, first_name, last_name, photo_url) VALUES (?,?,?,?,?)",
            (tg_id, username, first_name, last_name, photo_url),
        )
        db.commit()
        cur = db.execute("SELECT * FROM users WHERE id = ?", (cur.lastrowid,))
        return dict(cur.fetchone())


def create_post(user_id, text):
    with _conn() as db:
        cur = db.execute("INSERT INTO posts (user_id, text) VALUES (?,?)", (user_id, text))
        db.commit()
        cur = db.execute("SELECT * FROM posts WHERE id = ?", (cur.lastrowid,))
        return dict(cur.fetchone())


def delete_post(user_id, post_id):
    with _conn() as db:
        cur = db.execute("SELECT user_id FROM posts WHERE id = ?", (post_id,))
        row = cur.fetchone()
        if not row or row["user_id"] != user_id:
            return False
        db.execute("DELETE FROM posts WHERE id = ?", (post_id,))
        db.execute("DELETE FROM comments WHERE post_id = ?", (post_id,))
        db.execute("DELETE FROM likes WHERE post_id = ?", (post_id,))
        db.commit()
        return True


def _post_row_to_dict(r, current_user_id):
    """Дополняет строку поста лайками, liked_by_me, comments_count, is_mine."""
    return {
        "id": r["id"],
        "text": r["text"],
        "created_at": r["created_at"],
        "user_id": r["user_id"],
        "tg_id": r["tg_id"],
        "username": r["username"],
        "first_name": r["first_name"],
        "last_name": r["last_name"],
        "photo_url": r["photo_url"],
        "likes_count": r["likes_count"],
        "comments_count": r["comments_count"],
        "liked_by_me": bool(r["liked_by_me"]),
        "is_mine": r["user_id"] == current_user_id,
    }


POST_SELECT = """
    SELECT p.id, p.text, p.created_at,
           u.id as user_id, u.tg_id, u.username, u.first_name, u.last_name, u.photo_url,
           (SELECT COUNT(*) FROM likes WHERE post_id = p.id) AS likes_count,
           (SELECT COUNT(*) FROM comments WHERE post_id = p.id) AS comments_count,
           EXISTS(SELECT 1 FROM likes WHERE post_id = p.id AND user_id = ?) AS liked_by_me
    FROM posts p JOIN users u ON u.id = p.user_id
"""


def get_feed(current_user_id, only_following=False, limit=50, offset=0):
    with _conn() as db:
        if only_following:
            sql = POST_SELECT + """
                WHERE p.user_id = ?
                   OR p.user_id IN (SELECT following_id FROM follows WHERE follower_id = ?)
                ORDER BY p.created_at DESC LIMIT ? OFFSET ?
            """
            cur = db.execute(sql, (current_user_id, current_user_id, current_user_id, limit, offset))
        else:
            sql = POST_SELECT + " ORDER BY p.created_at DESC LIMIT ? OFFSET ?"
            cur = db.execute(sql, (current_user_id, limit, offset))
        return [_post_row_to_dict(r, current_user_id) for r in cur.fetchall()]


def get_user_posts(user_id, current_user_id):
    with _conn() as db:
        sql = POST_SELECT + " WHERE p.user_id = ? ORDER BY p.created_at DESC"
        cur = db.execute(sql, (current_user_id, user_id))
        return [_post_row_to_dict(r, current_user_id) for r in cur.fetchall()]


def get_post(post_id, current_user_id):
    with _conn() as db:
        sql = POST_SELECT + " WHERE p.id = ?"
        cur = db.execute(sql, (current_user_id, post_id))
        row = cur.fetchone()
        return _post_row_to_dict(row, current_user_id) if row else None


def toggle_like(user_id, post_id):
    with _conn() as db:
        cur = db.execute("SELECT 1 FROM likes WHERE user_id = ? AND post_id = ?", (user_id, post_id))
        exists = cur.fetchone()
        if exists:
            db.execute("DELETE FROM likes WHERE user_id = ? AND post_id = ?", (user_id, post_id))
            liked = False
        else:
            db.execute("INSERT INTO likes (user_id, post_id) VALUES (?,?)", (user_id, post_id))
            liked = True
        db.commit()
        cur = db.execute("SELECT COUNT(*) FROM likes WHERE post_id = ?", (post_id,))
        count = cur.fetchone()[0]
        return {"liked": liked, "count": count}


# ============ COMMENTS ============
def add_comment(user_id, post_id, text):
    with _conn() as db:
        cur = db.execute(
            "INSERT INTO comments (user_id, post_id, text) VALUES (?,?,?)",
            (user_id, post_id, text),
        )
        db.commit()
        return cur.lastrowid


def get_comments(post_id, current_user_id):
    with _conn() as db:
        cur = db.execute("""
            SELECT c.id, c.text, c.created_at, c.user_id,
                   u.tg_id, u.username, u.first_name, u.last_name, u.photo_url
            FROM comments c JOIN users u ON u.id = c.user_id
            WHERE c.post_id = ?
            ORDER BY c.created_at ASC
        """, (post_id,))
        return [{
            "id": r["id"],
            "text": r["text"],
            "created_at": r["created_at"],
            "user_id": r["user_id"],
            "tg_id": r["tg_id"],
            "username": r["username"],
            "first_name": r["first_name"],
            "last_name": r["last_name"],
            "photo_url": r["photo_url"],
            "is_mine": r["user_id"] == current_user_id,
        } for r in cur.fetchall()]


def delete_comment(user_id, comment_id):
    with _conn() as db:
        cur = db.execute("SELECT user_id FROM comments WHERE id = ?", (comment_id,))
        row = cur.fetchone()
        if not row or row["user_id"] != user_id:
            return False
        db.execute("DELETE FROM comments WHERE id = ?", (comment_id,))
        db.commit()
        return True


# ============ FOLLOWS ============
def toggle_follow(follower_id, following_id):
    if follower_id == following_id:
        return None
    with _conn() as db:
        cur = db.execute(
            "SELECT 1 FROM follows WHERE follower_id = ? AND following_id = ?",
            (follower_id, following_id),
        )
        exists = cur.fetchone()
        if exists:
            db.execute("DELETE FROM follows WHERE follower_id = ? AND following_id = ?",
                       (follower_id, following_id))
            following = False
        else:
            db.execute("INSERT INTO follows (follower_id, following_id) VALUES (?,?)",
                       (follower_id, following_id))
            following = True
        db.commit()
        cur = db.execute("SELECT COUNT(*) FROM follows WHERE following_id = ?", (following_id,))
        followers_count = cur.fetchone()[0]
        return {"following": following, "followers_count": followers_count}


def get_users_list(current_user_id, limit=100):
    with _conn() as db:
        cur = db.execute("""
            SELECT u.id, u.tg_id, u.username, u.first_name, u.last_name, u.photo_url,
                   (SELECT COUNT(*) FROM follows WHERE following_id = u.id) AS followers_count,
                   (SELECT COUNT(*) FROM posts WHERE user_id = u.id) AS posts_count,
                   EXISTS(SELECT 1 FROM follows WHERE follower_id = ? AND following_id = u.id) AS followed_by_me
            FROM users u
            WHERE u.id != ?
            ORDER BY followers_count DESC, u.created_at DESC
            LIMIT ?
        """, (current_user_id, current_user_id, limit))
        return [{
            "id": r["id"],
            "tg_id": r["tg_id"],
            "username": r["username"],
            "first_name": r["first_name"],
            "last_name": r["last_name"],
            "photo_url": r["photo_url"],
            "followers_count": r["followers_count"],
            "posts_count": r["posts_count"],
            "followed_by_me": bool(r["followed_by_me"]),
        } for r in cur.fetchall()]


def get_user_by_id(user_id, current_user_id):
    with _conn() as db:
        cur = db.execute("""
            SELECT u.id, u.tg_id, u.username, u.first_name, u.last_name, u.photo_url,
                   (SELECT COUNT(*) FROM follows WHERE following_id = u.id) AS followers_count,
                   (SELECT COUNT(*) FROM follows WHERE follower_id = u.id) AS following_count,
                   (SELECT COUNT(*) FROM posts WHERE user_id = u.id) AS posts_count,
                   EXISTS(SELECT 1 FROM follows WHERE follower_id = ? AND following_id = u.id) AS followed_by_me
            FROM users u WHERE u.id = ?
        """, (current_user_id, user_id))
        r = cur.fetchone()
        if not r:
            return None
        return {
            "id": r["id"],
            "tg_id": r["tg_id"],
            "username": r["username"],
            "first_name": r["first_name"],
            "last_name": r["last_name"],
            "photo_url": r["photo_url"],
            "followers_count": r["followers_count"],
            "following_count": r["following_count"],
            "posts_count": r["posts_count"],
            "followed_by_me": bool(r["followed_by_me"]),
        }


# ============ API HELPERS ============
def jr(data, status=200):
    return web.json_response(
        data, status=status,
        dumps=lambda x: json.dumps(x, ensure_ascii=False),
    )


async def current_user(request):
    init_data = request.headers.get("X-Init-Data", "")
    parsed = verify_init_data(init_data, BOT_TOKEN)
    if not parsed:
        return None
    user_json = parsed.get("user")
    if not user_json:
        return None
    u = json.loads(user_json)
    return get_or_create_user(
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
    only_following = request.query.get("only_following") == "1"
    posts = get_feed(user["id"], only_following=only_following)
    return jr({"posts": posts})


async def api_create_post(request):
    user = await current_user(request)
    if not user:
        return jr({"error": "unauthorized"}, 401)
    data = await request.json()
    text = (data.get("text") or "").strip()
    if not text or len(text) > 1000:
        return jr({"error": "text must be 1..1000 chars"}, 400)
    return jr({"post": create_post(user["id"], text)})


async def api_delete_post(request):
    user = await current_user(request)
    if not user:
        return jr({"error": "unauthorized"}, 401)
    try:
        post_id = int(request.match_info["post_id"])
    except (KeyError, ValueError):
        return jr({"error": "bad post id"}, 400)
    ok = delete_post(user["id"], post_id)
    if not ok:
        return jr({"error": "not found or not yours"}, 403)
    return jr({"ok": True})


async def api_like(request):
    user = await current_user(request)
    if not user:
        return jr({"error": "unauthorized"}, 401)
    try:
        post_id = int(request.match_info["post_id"])
    except (KeyError, ValueError):
        return jr({"error": "bad post id"}, 400)
    return jr(toggle_like(user["id"], post_id))


async def api_my_posts(request):
    user = await current_user(request)
    if not user:
        return jr({"error": "unauthorized"}, 401)
    return jr({"posts": get_user_posts(user["id"], user["id"])})


async def api_post_detail(request):
    user = await current_user(request)
    if not user:
        return jr({"error": "unauthorized"}, 401)
    try:
        post_id = int(request.match_info["post_id"])
    except (KeyError, ValueError):
        return jr({"error": "bad post id"}, 400)
    post = get_post(post_id, user["id"])
    if not post:
        return jr({"error": "not found"}, 404)
    return jr({"post": post, "comments": get_comments(post_id, user["id"])})


async def api_add_comment(request):
    user = await current_user(request)
    if not user:
        return jr({"error": "unauthorized"}, 401)
    try:
        post_id = int(request.match_info["post_id"])
    except (KeyError, ValueError):
        return jr({"error": "bad post id"}, 400)
    data = await request.json()
    text = (data.get("text") or "").strip()
    if not text or len(text) > 500:
        return jr({"error": "text must be 1..500 chars"}, 400)
    add_comment(user["id"], post_id, text)
    return jr({"comments": get_comments(post_id, user["id"])})


async def api_delete_comment(request):
    user = await current_user(request)
    if not user:
        return jr({"error": "unauthorized"}, 401)
    try:
        comment_id = int(request.match_info["comment_id"])
    except (KeyError, ValueError):
        return jr({"error": "bad comment id"}, 400)
    ok = delete_comment(user["id"], comment_id)
    if not ok:
        return jr({"error": "not found or not yours"}, 403)
    return jr({"ok": True})


async def api_users(request):
    user = await current_user(request)
    if not user:
        return jr({"error": "unauthorized"}, 401)
    return jr({"users": get_users_list(user["id"])})


async def api_user_detail(request):
    user = await current_user(request)
    if not user:
        return jr({"error": "unauthorized"}, 401)
    try:
        user_id = int(request.match_info["user_id"])
    except (KeyError, ValueError):
        return jr({"error": "bad user id"}, 400)
    target = get_user_by_id(user_id, user["id"])
    if not target:
        return jr({"error": "not found"}, 404)
    posts = get_user_posts(user_id, user["id"])
    return jr({"user": target, "posts": posts})


async def api_follow(request):
    user = await current_user(request)
    if not user:
        return jr({"error": "unauthorized"}, 401)
    try:
        target_id = int(request.match_info["user_id"])
    except (KeyError, ValueError):
        return jr({"error": "bad user id"}, 400)
    result = toggle_follow(user["id"], target_id)
    if result is None:
        return jr({"error": "cannot follow yourself"}, 400)
    return jr(result)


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
        f"Пиши посты, читай других, подписывайся.\n\n"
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
    init_db()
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

    # API
    app.router.add_get("/api/me", api_me)
    app.router.add_get("/api/feed", api_feed)
    app.router.add_post("/api/posts", api_create_post)
    app.router.add_delete("/api/posts/{post_id}", api_delete_post)
    app.router.add_get("/api/posts/{post_id}", api_post_detail)
    app.router.add_post("/api/posts/{post_id}/like", api_like)
    app.router.add_post("/api/posts/{post_id}/comments", api_add_comment)
    app.router.add_delete("/api/comments/{comment_id}", api_delete_comment)
    app.router.add_get("/api/my-posts", api_my_posts)
    app.router.add_get("/api/users", api_users)
    app.router.add_get("/api/users/{user_id}", api_user_detail)
    app.router.add_post("/api/users/{user_id}/follow", api_follow)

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
