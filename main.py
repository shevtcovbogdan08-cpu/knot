import hashlib
import hmac
import json
import logging
import os
import sqlite3
import uuid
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

BOT_TOKEN = "8655854186:AAFvMUovXhs09QOusCcQ6grU9QarirOtjVY"
WEBAPP_URL = "https://bot-1791632515-5832-sheva12.bothost.tech"
WEBAPP_MENU_URL = WEBAPP_URL + "?v=9"
WEBHOOK_PATH = "/webhook"
WEBHOOK_SECRET = "knot-secret-2026"
PORT = int(os.getenv("PORT", 3000))
DB_PATH = "knot.db"
UPLOAD_DIR = "uploads"

if not BOT_TOKEN or BOT_TOKEN.startswith("СЮДА"):
    raise RuntimeError("BOT_TOKEN не задан")

os.makedirs(UPLOAD_DIR, exist_ok=True)
logging.basicConfig(level=logging.INFO,
                    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s")
bot = Bot(token=BOT_TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
dp = Dispatcher()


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
            username TEXT, first_name TEXT, last_name TEXT,
            photo_url TEXT, bio TEXT DEFAULT '', is_verified INTEGER DEFAULT 0,
            chat_color TEXT DEFAULT '',
            last_seen TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );
        CREATE TABLE IF NOT EXISTS messages (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            from_user_id INTEGER NOT NULL, to_user_id INTEGER NOT NULL,
            text TEXT NOT NULL DEFAULT '',
            photo_url TEXT, voice_url TEXT, video_url TEXT,
            reply_to INTEGER, edited INTEGER DEFAULT 0,
            is_read INTEGER DEFAULT 0,
            is_sticker INTEGER DEFAULT 0,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );
        CREATE INDEX IF NOT EXISTS idx_msg_from_to ON messages(from_user_id, to_user_id);
        CREATE INDEX IF NOT EXISTS idx_msg_to ON messages(to_user_id, is_read);
        CREATE TABLE IF NOT EXISTS reactions (
            message_id INTEGER NOT NULL, user_id INTEGER NOT NULL,
            emoji TEXT NOT NULL, PRIMARY KEY (message_id, user_id)
        );
        CREATE TABLE IF NOT EXISTS dialog_states (
            user_id INTEGER NOT NULL, other_id INTEGER NOT NULL,
            pinned INTEGER DEFAULT 0, archived INTEGER DEFAULT 0,
            label TEXT DEFAULT '', muted INTEGER DEFAULT 0,
            PRIMARY KEY (user_id, other_id)
        );
        CREATE TABLE IF NOT EXISTS typing (
            user_id INTEGER NOT NULL, other_id INTEGER NOT NULL,
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            PRIMARY KEY (user_id, other_id)
        );
        """)
        for sql in [
            "ALTER TABLE messages ADD COLUMN photo_url TEXT",
            "ALTER TABLE messages ADD COLUMN voice_url TEXT",
            "ALTER TABLE messages ADD COLUMN video_url TEXT",
            "ALTER TABLE messages ADD COLUMN reply_to INTEGER",
            "ALTER TABLE messages ADD COLUMN edited INTEGER DEFAULT 0",
            "ALTER TABLE messages ADD COLUMN is_sticker INTEGER DEFAULT 0",
            "ALTER TABLE users ADD COLUMN is_verified INTEGER DEFAULT 0",
            "ALTER TABLE users ADD COLUMN last_seen TIMESTAMP",
            "ALTER TABLE users ADD COLUMN chat_color TEXT DEFAULT ''",
            "ALTER TABLE dialog_states ADD COLUMN label TEXT DEFAULT ''",
            "ALTER TABLE dialog_states ADD COLUMN muted INTEGER DEFAULT 0",
        ]:
            try:
                db.execute(sql)
            except sqlite3.OperationalError:
                pass


def get_or_create_user(tg_id, username, first_name, last_name, photo_url):
    with _conn() as db:
        cur = db.execute("SELECT * FROM users WHERE tg_id = ?", (tg_id,))
        row = cur.fetchone()
        if row:
            db.execute("UPDATE users SET last_seen = CURRENT_TIMESTAMP WHERE id = ?", (row["id"],))
            db.commit()
            return dict(row)
        cur = db.execute(
            "INSERT INTO users (tg_id, username, first_name, last_name, photo_url) VALUES (?,?,?,?,?)",
            (tg_id, username, first_name, last_name, photo_url))
        db.commit()
        cur = db.execute("SELECT * FROM users WHERE id = ?", (cur.lastrowid,))
        return dict(cur.fetchone())


def update_bio(user_id, bio):
    with _conn() as db:
        db.execute("UPDATE users SET bio = ? WHERE id = ?", (bio[:200], user_id))
        db.commit()


def update_chat_color(user_id, color):
    with _conn() as db:
        db.execute("UPDATE users SET chat_color = ? WHERE id = ?", (color[:20], user_id))
        db.commit()


def _user_dict(r):
    d = {"id": r["id"], "tg_id": r["tg_id"], "username": r["username"],
         "first_name": r["first_name"], "last_name": r["last_name"],
         "photo_url": r["photo_url"], "bio": r["bio"]}
    for k, default in [("is_verified", False), ("last_seen", None), ("chat_color", "")]:
        try:
            v = r[k]
            d[k] = bool(v) if k == "is_verified" else v
        except (KeyError, IndexError):
            d[k] = default
    return d


def get_user_by_id(user_id):
    with _conn() as db:
        cur = db.execute("SELECT * FROM users WHERE id = ?", (user_id,))
        r = cur.fetchone()
        return dict(r) if r else None


def get_users_list(current_user_id, limit=100):
    with _conn() as db:
        cur = db.execute("SELECT * FROM users WHERE id != ? ORDER BY last_seen DESC LIMIT ?",
                         (current_user_id, limit))
        return [_user_dict(r) for r in cur.fetchall()]


def search_users(current_user_id, q, limit=50):
    like = f"%{q}%"
    with _conn() as db:
        cur = db.execute("""
            SELECT * FROM users
            WHERE id != ? AND (first_name LIKE ? OR last_name LIKE ? OR username LIKE ?)
            ORDER BY last_seen DESC LIMIT ?
        """, (current_user_id, like, like, like, limit))
        return [_user_dict(r) for r in cur.fetchall()]


def _get_state(user_id, other_id):
    with _conn() as db:
        cur = db.execute("SELECT * FROM dialog_states WHERE user_id = ? AND other_id = ?",
                         (user_id, other_id))
        r = cur.fetchone()
        return dict(r) if r else {"pinned": 0, "archived": 0, "label": "", "muted": 0}


def _update_state(user_id, other_id, **kwargs):
    with _conn() as db:
        cur = db.execute("SELECT 1 FROM dialog_states WHERE user_id = ? AND other_id = ?",
                         (user_id, other_id))
        exists = cur.fetchone()
        if not exists:
            db.execute("INSERT INTO dialog_states (user_id, other_id) VALUES (?,?)",
                       (user_id, other_id))
        sets = ", ".join(f"{k} = ?" for k in kwargs)
        vals = list(kwargs.values()) + [user_id, other_id]
        db.execute(f"UPDATE dialog_states SET {sets} WHERE user_id = ? AND other_id = ?", vals)
        db.commit()


def toggle_pin(user_id, other_id):
    st = _get_state(user_id, other_id)
    new_val = 0 if st["pinned"] else 1
    _update_state(user_id, other_id, pinned=new_val)
    return {"pinned": bool(new_val)}


def toggle_archive(user_id, other_id):
    st = _get_state(user_id, other_id)
    new_val = 0 if st["archived"] else 1
    _update_state(user_id, other_id, archived=new_val)
    return {"archived": bool(new_val)}


def toggle_mute(user_id, other_id):
    st = _get_state(user_id, other_id)
    new_val = 0 if st["muted"] else 1
    _update_state(user_id, other_id, muted=new_val)
    return {"muted": bool(new_val)}


def set_label(user_id, other_id, label):
    if label not in ("", "important", "work", "personal", "family"):
        label = ""
    _update_state(user_id, other_id, label=label)
    return {"label": label}


def get_dialogs(user_id, include_archived=False):
    with _conn() as db:
        cur = db.execute("""
            WITH partners AS (
                SELECT CASE WHEN from_user_id = ? THEN to_user_id ELSE from_user_id END AS other_id,
                       MAX(id) AS last_msg_id
                FROM messages WHERE from_user_id = ? OR to_user_id = ?
                GROUP BY other_id
            )
            SELECT u.id, u.tg_id, u.username, u.first_name, u.last_name, u.photo_url, u.bio,
                   u.is_verified, u.last_seen,
                   m.text AS last_text, m.photo_url AS last_photo,
                   m.voice_url AS last_voice, m.video_url AS last_video,
                   m.is_sticker AS last_sticker,
                   m.from_user_id AS last_from, m.created_at AS last_at,
                   (SELECT COUNT(*) FROM messages
                    WHERE from_user_id = u.id AND to_user_id = ? AND is_read = 0) AS unread,
                   COALESCE(ds.pinned, 0) AS pinned,
                   COALESCE(ds.archived, 0) AS archived,
                   COALESCE(ds.label, '') AS label,
                   COALESCE(ds.muted, 0) AS muted
            FROM partners p
            JOIN users u ON u.id = p.other_id
            JOIN messages m ON m.id = p.last_msg_id
            LEFT JOIN dialog_states ds ON ds.user_id = ? AND ds.other_id = u.id
            ORDER BY ds.pinned DESC, m.id DESC
        """, (user_id, user_id, user_id, user_id, user_id))
        result = []
        for r in cur.fetchall():
            result.append({
                "user": {"id": r["id"], "tg_id": r["tg_id"], "username": r["username"],
                         "first_name": r["first_name"], "last_name": r["last_name"],
                         "photo_url": r["photo_url"], "bio": r["bio"],
                         "is_verified": bool(r["is_verified"]), "last_seen": r["last_seen"]},
                "last_text": r["last_text"], "last_photo": r["last_photo"],
                "last_voice": r["last_voice"], "last_video": r["last_video"],
                "last_sticker": r["last_sticker"],
                "last_from": r["last_from"], "last_at": r["last_at"],
                "unread": r["unread"],
                "pinned": bool(r["pinned"]), "archived": bool(r["archived"]),
                "label": r["label"], "muted": bool(r["muted"]),
            })
        return [d for d in result if d["archived"] == include_archived]


def _attach_reactions(db, user_id, msgs):
    if not msgs:
        return
    ids = [m["id"] for m in msgs if isinstance(m["id"], int)]
    if not ids:
        return
    placeholders = ",".join("?" * len(ids))
    cur = db.execute(f"""
        SELECT message_id, emoji, COUNT(*) AS cnt,
               SUM(CASE WHEN user_id = ? THEN 1 ELSE 0 END) AS mine
        FROM reactions WHERE message_id IN ({placeholders})
        GROUP BY message_id, emoji
    """, [user_id] + ids)
    by_msg = {}
    for r in cur.fetchall():
        by_msg.setdefault(r["message_id"], []).append(
            {"emoji": r["emoji"], "count": r["cnt"], "mine": bool(r["mine"])})
    for m in msgs:
        m["reactions"] = by_msg.get(m["id"], [])


def _msg_dict(r, user_id):
    return {"id": r["id"], "from_user_id": r["from_user_id"], "to_user_id": r["to_user_id"],
            "text": r["text"] or "",
            "photo_url": r["photo_url"],
            "voice_url": r["voice_url"] if "voice_url" in r.keys() else None,
            "video_url": r["video_url"] if "video_url" in r.keys() else None,
            "is_sticker": bool(r["is_sticker"]) if "is_sticker" in r.keys() else False,
            "reply_to": r["reply_to"],
            "edited": bool(r["edited"]) if "edited" in r.keys() else False,
            "created_at": r["created_at"], "is_mine": r["from_user_id"] == user_id,
            "is_read": bool(r["is_read"]), "reactions": []}


def get_messages(user_id, other_id, limit=200):
    with _conn() as db:
        cur = db.execute("""
            SELECT * FROM messages
            WHERE (from_user_id = ? AND to_user_id = ?) OR (from_user_id = ? AND to_user_id = ?)
            ORDER BY id ASC LIMIT ?
        """, (user_id, other_id, other_id, user_id, limit))
        msgs = [_msg_dict(r, user_id) for r in cur.fetchall()]
        _attach_reactions(db, user_id, msgs)
        db.execute("UPDATE messages SET is_read = 1 WHERE from_user_id = ? AND to_user_id = ? AND is_read = 0",
                   (other_id, user_id))
        db.commit()
        return msgs


def get_new_messages(user_id, other_id, after_id):
    with _conn() as db:
        cur = db.execute("""
            SELECT * FROM messages WHERE id > ?
              AND ((from_user_id = ? AND to_user_id = ?) OR (from_user_id = ? AND to_user_id = ?))
            ORDER BY id ASC
        """, (after_id, user_id, other_id, other_id, user_id))
        msgs = [_msg_dict(r, user_id) for r in cur.fetchall()]
        _attach_reactions(db, user_id, msgs)
        db.execute("UPDATE messages SET is_read = 1 WHERE from_user_id = ? AND to_user_id = ? AND is_read = 0",
                   (other_id, user_id))
        db.commit()
        return msgs


def send_message(from_id, to_id, text, photo_url=None, voice_url=None, video_url=None,
                 reply_to=None, is_sticker=False):
    with _conn() as db:
        cur = db.execute(
            "INSERT INTO messages (from_user_id, to_user_id, text, photo_url, voice_url, video_url, reply_to, is_sticker) "
            "VALUES (?,?,?,?,?,?,?,?)",
            (from_id, to_id, text or "", photo_url, voice_url, video_url, reply_to, 1 if is_sticker else 0))
        db.commit()
        cur = db.execute("SELECT * FROM messages WHERE id = ?", (cur.lastrowid,))
        return _msg_dict(cur.fetchone(), from_id)


def edit_message(user_id, message_id, new_text):
    with _conn() as db:
        cur = db.execute("SELECT from_user_id FROM messages WHERE id = ?", (message_id,))
        row = cur.fetchone()
        if not row or row["from_user_id"] != user_id:
            return None
        db.execute("UPDATE messages SET text = ?, edited = 1 WHERE id = ?", (new_text, message_id))
        db.commit()
        return {"id": message_id, "text": new_text, "edited": True}


def toggle_reaction(user_id, message_id, emoji):
    with _conn() as db:
        cur = db.execute("SELECT emoji FROM reactions WHERE message_id = ? AND user_id = ?",
                         (message_id, user_id))
        row = cur.fetchone()
        db.execute("DELETE FROM reactions WHERE message_id = ? AND user_id = ?",
                   (message_id, user_id))
        if not (row and row["emoji"] == emoji):
            db.execute("INSERT INTO reactions (message_id, user_id, emoji) VALUES (?,?,?)",
                       (message_id, user_id, emoji))
        db.commit()
        cur = db.execute("""
            SELECT emoji, COUNT(*) AS cnt, SUM(CASE WHEN user_id = ? THEN 1 ELSE 0 END) AS mine
            FROM reactions WHERE message_id = ? GROUP BY emoji
        """, (user_id, message_id))
        return {"reactions": [{"emoji": r["emoji"], "count": r["cnt"], "mine": bool(r["mine"])}
                              for r in cur.fetchall()]}


def search_messages(user_id, query, limit=50):
    like = f"%{query}%"
    with _conn() as db:
        cur = db.execute("""
            SELECT m.*, CASE WHEN m.from_user_id = ? THEN m.to_user_id ELSE m.from_user_id END AS other_id
            FROM messages m
            WHERE (m.from_user_id = ? OR m.to_user_id = ?) AND m.text LIKE ?
            ORDER BY m.id DESC LIMIT ?
        """, (user_id, user_id, user_id, like, limit))
        results = []
        for r in cur.fetchall():
            other = get_user_by_id(r["other_id"])
            results.append({
                "id": r["id"], "text": r["text"], "created_at": r["created_at"],
                "from_user_id": r["from_user_id"], "to_user_id": r["to_user_id"],
                "other_id": r["other_id"],
                "other_name": ((other["first_name"] + " " + (other["last_name"] or "")).strip()
                               if other else "?"),
                "other_photo": other["photo_url"] if other else None,
                "is_mine": r["from_user_id"] == user_id,
            })
        return results


def delete_message(user_id, message_id):
    with _conn() as db:
        cur = db.execute("SELECT from_user_id FROM messages WHERE id = ?", (message_id,))
        row = cur.fetchone()
        if not row or row["from_user_id"] != user_id:
            return False
        db.execute("DELETE FROM messages WHERE id = ?", (message_id,))
        db.execute("DELETE FROM reactions WHERE message_id = ?", (message_id,))
        db.commit()
        return True


def get_message_statuses(user_id, other_id):
    with _conn() as db:
        cur = db.execute("SELECT id, is_read FROM messages WHERE from_user_id = ? AND to_user_id = ?",
                         (user_id, other_id))
        return {str(r["id"]): bool(r["is_read"]) for r in cur.fetchall()}


def mark_read(user_id, other_id):
    with _conn() as db:
        db.execute("UPDATE messages SET is_read = 1 WHERE from_user_id = ? AND to_user_id = ? AND is_read = 0",
                   (other_id, user_id))
        db.commit()


def get_total_unread(user_id):
    with _conn() as db:
        cur = db.execute("SELECT COUNT(*) FROM messages WHERE to_user_id = ? AND is_read = 0", (user_id,))
        return cur.fetchone()[0]


def set_typing(user_id, other_id):
    with _conn() as db:
        db.execute("""
            INSERT INTO typing (user_id, other_id, updated_at) VALUES (?,?,CURRENT_TIMESTAMP)
            ON CONFLICT(user_id, other_id) DO UPDATE SET updated_at = CURRENT_TIMESTAMP
        """, (user_id, other_id))
        db.commit()


def is_typing(user_id, other_id):
    with _conn() as db:
        cur = db.execute("SELECT (julianday('now') - julianday(updated_at)) * 86400 AS diff "
                         "FROM typing WHERE user_id = ? AND other_id = ?",
                         (other_id, user_id))
        r = cur.fetchone()
        if not r or r["diff"] is None:
            return False
        return r["diff"] < 6


async def notify(tg_id, text, chat_with=None):
    if not tg_id:
        return
    kb = None
    if chat_with:
        kb = InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text="💬 Открыть чат",
                                 web_app=WebAppInfo(url=f"{WEBAPP_MENU_URL}&chat={chat_with}"))]])
    try:
        await bot.send_message(tg_id, text, disable_web_page_preview=True, reply_markup=kb)
    except Exception as e:
        logging.warning(f"notify failed to {tg_id}: {e}")


def jr(data, status=200):
    return web.json_response(data, status=status,
                             dumps=lambda x: json.dumps(x, ensure_ascii=False))


async def current_user(request):
    init_data = request.headers.get("X-Init-Data", "")
    parsed = verify_init_data(init_data, BOT_TOKEN)
    if not parsed:
        return None
    user_json = parsed.get("user")
    if not user_json:
        return None
    u = json.loads(user_json)
    return get_or_create_user(u["id"], u.get("username", ""), u.get("first_name", ""),
                              u.get("last_name", ""), u.get("photo_url", ""))


async def api_me(request):
    user = await current_user(request)
    if not user:
        return jr({"error": "unauthorized"}, 401)
    user["unread"] = get_total_unread(user["id"])
    return jr({"user": user})


async def api_update_bio(request):
    user = await current_user(request)
    if not user:
        return jr({"error": "unauthorized"}, 401)
    data = await request.json()
    update_bio(user["id"], (data.get("bio") or "").strip())
    return jr({"ok": True})


async def api_set_chat_color(request):
    user = await current_user(request)
    if not user:
        return jr({"error": "unauthorized"}, 401)
    data = await request.json()
    color = (data.get("color") or "").strip()
    update_chat_color(user["id"], color)
    return jr({"ok": True, "color": color})


async def api_dialogs(request):
    user = await current_user(request)
    if not user:
        return jr({"error": "unauthorized"}, 401)
    include_archived = request.query.get("archived") == "1"
    return jr({"dialogs": get_dialogs(user["id"], include_archived)})


async def api_pin_dialog(request):
    user = await current_user(request)
    if not user:
        return jr({"error": "unauthorized"}, 401)
    try:
        other_id = int(request.match_info["user_id"])
    except (KeyError, ValueError):
        return jr({"error": "bad user id"}, 400)
    return jr(toggle_pin(user["id"], other_id))


async def api_archive_dialog(request):
    user = await current_user(request)
    if not user:
        return jr({"error": "unauthorized"}, 401)
    try:
        other_id = int(request.match_info["user_id"])
    except (KeyError, ValueError):
        return jr({"error": "bad user id"}, 400)
    return jr(toggle_archive(user["id"], other_id))


async def api_mute_dialog(request):
    user = await current_user(request)
    if not user:
        return jr({"error": "unauthorized"}, 401)
    try:
        other_id = int(request.match_info["user_id"])
    except (KeyError, ValueError):
        return jr({"error": "bad user id"}, 400)
    return jr(toggle_mute(user["id"], other_id))


async def api_label_dialog(request):
    user = await current_user(request)
    if not user:
        return jr({"error": "unauthorized"}, 401)
    try:
        other_id = int(request.match_info["user_id"])
    except (KeyError, ValueError):
        return jr({"error": "bad user id"}, 400)
    data = await request.json()
    return jr(set_label(user["id"], other_id, (data.get("label") or "").strip()))


async def api_messages(request):
    user = await current_user(request)
    if not user:
        return jr({"error": "unauthorized"}, 401)
    try:
        other_id = int(request.match_info["user_id"])
    except (KeyError, ValueError):
        return jr({"error": "bad user id"}, 400)
    other = get_user_by_id(other_id)
    if not other:
        return jr({"error": "user not found"}, 404)
    return jr({"user": _user_dict(other), "messages": get_messages(user["id"], other_id)})


async def api_send_message(request):
    user = await current_user(request)
    if not user:
        return jr({"error": "unauthorized"}, 401)
    try:
        to_id = int(request.match_info["user_id"])
    except (KeyError, ValueError):
        return jr({"error": "bad user id"}, 400)
    if to_id == user["id"]:
        return jr({"error": "cannot message yourself"}, 400)
    data = await request.json()
    text = (data.get("text") or "").strip()
    photo_url = data.get("photo_url")
    voice_url = data.get("voice_url")
    video_url = data.get("video_url")
    reply_to = data.get("reply_to")
    is_sticker = bool(data.get("is_sticker"))
    if not text and not photo_url and not voice_url and not video_url:
        return jr({"error": "empty message"}, 400)
    if len(text) > 4000:
        return jr({"error": "text too long"}, 400)
    target = get_user_by_id(to_id)
    if not target:
        return jr({"error": "user not found"}, 404)
    msg = send_message(user["id"], to_id, text, photo_url, voice_url, video_url, reply_to, is_sticker)

    # Проверяем mute у получателя — если включён, не уведомляем
    st = _get_state(to_id, user["id"])
    if st["muted"]:
        return jr({"message": msg})

    if is_sticker:
        preview = "⭐ Стикер"
    elif video_url:
        preview = "🎬 Кружок"
    elif voice_url:
        preview = "🎤 Голосовое"
    elif photo_url and not text:
        preview = "📷 Фото"
    elif text.startswith("ENC:"):
        preview = "🔒 Зашифрованное сообщение"
    else:
        preview = text[:100] + ("…" if len(text) > 100 else "")

    name = user["first_name"] or "Кто-то"
    await notify(target["tg_id"], f"💬 <b>{name}</b>:\n\n{preview}", chat_with=user["id"])
    return jr({"message": msg})


async def api_new_messages(request):
    user = await current_user(request)
    if not user:
        return jr({"error": "unauthorized"}, 401)
    try:
        other_id = int(request.match_info["user_id"])
        after_id = int(request.query.get("after", "0"))
    except (KeyError, ValueError):
        return jr({"error": "bad params"}, 400)
    return jr({"messages": get_new_messages(user["id"], other_id, after_id)})


async def api_message_statuses(request):
    user = await current_user(request)
    if not user:
        return jr({"error": "unauthorized"}, 401)
    try:
        other_id = int(request.match_info["user_id"])
    except (KeyError, ValueError):
        return jr({"error": "bad user id"}, 400)
    return jr({"statuses": get_message_statuses(user["id"], other_id)})


async def api_mark_read(request):
    user = await current_user(request)
    if not user:
        return jr({"error": "unauthorized"}, 401)
    try:
        other_id = int(request.match_info["user_id"])
    except (KeyError, ValueError):
        return jr({"error": "bad user id"}, 400)
    mark_read(user["id"], other_id)
    return jr({"ok": True})


async def api_delete_message(request):
    user = await current_user(request)
    if not user:
        return jr({"error": "unauthorized"}, 401)
    try:
        msg_id = int(request.match_info["message_id"])
    except (KeyError, ValueError):
        return jr({"error": "bad message id"}, 400)
    if delete_message(user["id"], msg_id):
        return jr({"ok": True})
    return jr({"error": "not found or not yours"}, 403)


async def api_edit_message(request):
    user = await current_user(request)
    if not user:
        return jr({"error": "unauthorized"}, 401)
    try:
        msg_id = int(request.match_info["message_id"])
    except (KeyError, ValueError):
        return jr({"error": "bad message id"}, 400)
    data = await request.json()
    text = (data.get("text") or "").strip()
    if not text or len(text) > 4000:
        return jr({"error": "text must be 1..4000 chars"}, 400)
    result = edit_message(user["id"], msg_id, text)
    if not result:
        return jr({"error": "not found or not yours"}, 403)
    return jr(result)


async def api_react(request):
    user = await current_user(request)
    if not user:
        return jr({"error": "unauthorized"}, 401)
    try:
        msg_id = int(request.match_info["message_id"])
    except (KeyError, ValueError):
        return jr({"error": "bad message id"}, 400)
    data = await request.json()
    emoji = (data.get("emoji") or "❤️").strip()[:4]
    return jr(toggle_reaction(user["id"], msg_id, emoji))


async def api_typing(request):
    user = await current_user(request)
    if not user:
        return jr({"error": "unauthorized"}, 401)
    try:
        other_id = int(request.match_info["user_id"])
    except (KeyError, ValueError):
        return jr({"error": "bad user id"}, 400)
    set_typing(user["id"], other_id)
    return jr({"ok": True})


async def api_is_typing(request):
    user = await current_user(request)
    if not user:
        return jr({"error": "unauthorized"}, 401)
    try:
        other_id = int(request.match_info["user_id"])
    except (KeyError, ValueError):
        return jr({"error": "bad user id"}, 400)
    return jr({"typing": is_typing(user["id"], other_id)})


async def api_search_messages(request):
    user = await current_user(request)
    if not user:
        return jr({"error": "unauthorized"}, 401)
    q = (request.query.get("q") or "").strip()
    if len(q) < 2:
        return jr({"results": []})
    return jr({"results": search_messages(user["id"], q)})


async def api_upload_photo(request):
    return await _upload(request, "photo", 5, ("jpg", "jpeg", "png", "gif", "webp"), "photo_url", "jpg")


async def api_upload_voice(request):
    return await _upload(request, "voice", 10, ("webm", "ogg", "mp3", "m4a", "wav"), "voice_url", "webm")


async def api_upload_video(request):
    return await _upload(request, "video", 20, ("webm", "mp4", "mov"), "video_url", "webm")


async def _upload(request, field_name, max_mb, ok_exts, resp_key, default_ext):
    user = await current_user(request)
    if not user:
        return jr({"error": "unauthorized"}, 401)
    reader = await request.multipart()
    field = await reader.next()
    if not field or field.name != field_name:
        return jr({"error": f"field '{field_name}' expected"}, 400)
    ext = default_ext
    if field.filename and "." in field.filename:
        ext = field.filename.rsplit(".", 1)[-1].lower()[:5]
    if ext not in ok_exts:
        ext = default_ext
    fname = f"{uuid.uuid4().hex}.{ext}"
    fpath = os.path.join(UPLOAD_DIR, fname)
    size = 0
    with open(fpath, "wb") as f:
        while True:
            chunk = await field.read_chunk()
            if not chunk:
                break
            size += len(chunk)
            if size > max_mb * 1024 * 1024:
                f.close(); os.remove(fpath)
                return jr({"error": f"too large (max {max_mb} MB)"}, 413)
            f.write(chunk)
    return jr({resp_key: f"/uploads/{fname}"})


async def api_users(request):
    user = await current_user(request)
    if not user:
        return jr({"error": "unauthorized"}, 401)
    return jr({"users": get_users_list(user["id"])})


async def api_search_users(request):
    user = await current_user(request)
    if not user:
        return jr({"error": "unauthorized"}, 401)
    q = (request.query.get("q") or "").strip()
    if len(q) < 2:
        return jr({"users": []})
    return jr({"users": search_users(user["id"], q)})


async def api_user_detail(request):
    user = await current_user(request)
    if not user:
        return jr({"error": "unauthorized"}, 401)
    try:
        user_id = int(request.match_info["user_id"])
    except (KeyError, ValueError):
        return jr({"error": "bad user id"}, 400)
    target = get_user_by_id(user_id)
    if not target:
        return jr({"error": "not found"}, 404)
    return jr({"user": _user_dict(target)})


def open_app_kb():
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="💬 Открыть Knot", web_app=WebAppInfo(url=WEBAPP_MENU_URL))]])


@dp.message(CommandStart())
async def cmd_start(msg: Message):
    name = msg.from_user.first_name or "друг"
    await msg.answer(
        f"Привет, <b>{name}</b>! 👋\n\n<b>💬 Knot</b> — мессенджер в Telegram.\n"
        f"🔒 Все сообщения шифруются.\n\nЖми кнопку 👇",
        reply_markup=open_app_kb())


@dp.message(Command("help"))
async def cmd_help(msg: Message):
    await msg.answer("<b>Команды:</b>\n• /start — открыть Knot\n• /help — справка")


@dp.message(Command("about"))
async def cmd_about(msg: Message):
    await msg.answer("💬 <b>Knot</b>\n<i>Tie your world together</i>\n\n🔒 Сквозное шифрование текста.")


NO_CACHE_HEADERS = {"Cache-Control": "no-store, no-cache, must-revalidate, max-age=0",
                    "Pragma": "no-cache", "Expires": "0"}


async def on_startup(app):
    init_db()
    logging.info("🗄️ БД инициализирована")
    webhook_url = f"{WEBAPP_URL.rstrip('/')}{WEBHOOK_PATH}"
    await bot.set_webhook(url=webhook_url, secret_token=WEBHOOK_SECRET, drop_pending_updates=True)
    try:
        await bot.set_chat_menu_button(
            menu_button=MenuButtonWebApp(text="Открыть Knot", web_app=WebAppInfo(url=WEBAPP_MENU_URL)))
    except Exception as e:
        logging.warning(f"menu button: {e}")
    me = await bot.get_me()
    logging.info(f"✅ Webhook: {webhook_url}")
    logging.info(f"✅ Бот: @{me.username}")
    logging.info(f"✅ Mini App: {WEBAPP_MENU_URL}")


async def on_shutdown(app):
    await bot.delete_webhook()
    await bot.session.close()


def create_app():
    app = web.Application(client_max_size=25 * 1024 * 1024)
    handler = SimpleRequestHandler(dispatcher=dp, bot=bot, secret_token=WEBHOOK_SECRET)
    handler.register(app, path=WEBHOOK_PATH)
    setup_application(app, dp, bot=bot)

    app.router.add_get("/api/me", api_me)
    app.router.add_post("/api/me/bio", api_update_bio)
    app.router.add_post("/api/me/chat-color", api_set_chat_color)
    app.router.add_get("/api/dialogs", api_dialogs)
    app.router.add_post("/api/dialogs/{user_id}/pin", api_pin_dialog)
    app.router.add_post("/api/dialogs/{user_id}/archive", api_archive_dialog)
    app.router.add_post("/api/dialogs/{user_id}/mute", api_mute_dialog)
    app.router.add_post("/api/dialogs/{user_id}/label", api_label_dialog)
    app.router.add_get("/api/messages/{user_id}", api_messages)
    app.router.add_post("/api/messages/{user_id}", api_send_message)
    app.router.add_get("/api/messages/{user_id}/new", api_new_messages)
    app.router.add_get("/api/messages/{user_id}/statuses", api_message_statuses)
    app.router.add_post("/api/messages/{user_id}/read", api_mark_read)
    app.router.add_delete("/api/messages/{message_id}", api_delete_message)
    app.router.add_patch("/api/messages/{message_id}", api_edit_message)
    app.router.add_post("/api/messages/{message_id}/react", api_react)
    app.router.add_post("/api/typing/{user_id}", api_typing)
    app.router.add_get("/api/typing/{user_id}", api_is_typing)
    app.router.add_get("/api/search-messages", api_search_messages)
    app.router.add_post("/api/upload", api_upload_photo)
    app.router.add_post("/api/upload-voice", api_upload_voice)
    app.router.add_post("/api/upload-video", api_upload_video)
    app.router.add_get("/api/users", api_users)
    app.router.add_get("/api/search", api_search_users)
    app.router.add_get("/api/users/{user_id}", api_user_detail)

    base_dir = os.path.dirname(os.path.abspath(__file__))
    index_file = os.path.join(base_dir, "index.html")

    async def index(request):
        if not os.path.exists(index_file):
            return web.Response(text="index.html not found", status=404)
        return web.FileResponse(index_file, headers=NO_CACHE_HEADERS)

    async def favicon(request):
        ico = os.path.join(base_dir, "favicon.ico")
        if os.path.exists(ico):
            return web.FileResponse(ico, headers=NO_CACHE_HEADERS)
        return web.Response(status=204, headers=NO_CACHE_HEADERS)

    app.router.add_get("/", index)
    app.router.add_get("/favicon.ico", favicon)
    app.router.add_static("/uploads/", path=UPLOAD_DIR, name="uploads")

    app.on_startup.append(on_startup)
    app.on_shutdown.append(on_shutdown)
    return app


if __name__ == "__main__":
    web.run_app(create_app(), host="0.0.0.0", port=PORT)
