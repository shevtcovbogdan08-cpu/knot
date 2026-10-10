import hashlib
import hmac
import json
import logging
import os
import re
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
WEBAPP_MENU_URL = WEBAPP_URL + "?v=24"
WEBHOOK_PATH = "/webhook"
WEBHOOK_SECRET = "knot-secret-2026"
PORT = int(os.getenv("PORT", 3000))
DB_PATH = "knot.db"
UPLOAD_DIR = "uploads"

if not BOT_TOKEN or BOT_TOKEN.startswith("СЮДА"):
    raise RuntimeError("BOT_TOKEN не задан")

os.makedirs(UPLOAD_DIR, exist_ok=True)
logging.basicConfig(level=logging.INFO, format="%(asctime)s | %(levelname)s | %(name)s | %(message)s")
bot = Bot(token=BOT_TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
dp = Dispatcher()

# ═══════════════════════════ REALTIME HUB ═══════════════════════════
ws_clients = {}  # user_id -> set of WebSocketResponse

async def ws_broadcast(user_ids, event, data):
    payload = json.dumps({"event": event, "data": data}, ensure_ascii=False, default=str)
    for uid in set(user_ids):
        dead = []
        for ws in list(ws_clients.get(uid, set())):
            try:
                await ws.send_str(payload)
            except Exception:
                dead.append(ws)
        for ws in dead:
            ws_clients.get(uid, set()).discard(ws)

async def cleanup_expired_messages():
    with _conn() as db:
        db.execute("DELETE FROM messages WHERE expires_at IS NOT NULL AND expires_at <= CURRENT_TIMESTAMP")
        db.commit()




# ═══════════════════════════ AUTH ═══════════════════════════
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


# ═══════════════════════════ DB ═══════════════════════════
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
            photo_url TEXT, bio TEXT DEFAULT '',
            is_verified INTEGER DEFAULT 0,
            chat_color TEXT DEFAULT '',
            last_seen TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );
        CREATE TABLE IF NOT EXISTS messages (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            from_user_id INTEGER NOT NULL, to_user_id INTEGER NOT NULL DEFAULT 0,
            group_id INTEGER,
            text TEXT NOT NULL DEFAULT '',
            photo_url TEXT, voice_url TEXT, video_url TEXT,
            file_url TEXT, file_name TEXT, file_size INTEGER DEFAULT 0,
            geo_lat REAL, geo_lon REAL,
            reply_to INTEGER, edited INTEGER DEFAULT 0,
            is_read INTEGER DEFAULT 0, is_sticker INTEGER DEFAULT 0,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );
        CREATE INDEX IF NOT EXISTS idx_msg_from_to ON messages(from_user_id, to_user_id);
        CREATE INDEX IF NOT EXISTS idx_msg_to ON messages(to_user_id, is_read);
        CREATE INDEX IF NOT EXISTS idx_msg_group ON messages(group_id);
        CREATE TABLE IF NOT EXISTS reactions (
            message_id INTEGER NOT NULL, user_id INTEGER NOT NULL,
            emoji TEXT NOT NULL, PRIMARY KEY (message_id, user_id)
        );
        CREATE TABLE IF NOT EXISTS dialog_states (
            user_id INTEGER NOT NULL, other_id INTEGER NOT NULL,
            pinned INTEGER DEFAULT 0, archived INTEGER DEFAULT 0,
            label TEXT DEFAULT '', muted INTEGER DEFAULT 0,
            wallpaper TEXT DEFAULT '',
            PRIMARY KEY (user_id, other_id)
        );
        CREATE TABLE IF NOT EXISTS typing (
            user_id INTEGER NOT NULL, other_id INTEGER NOT NULL,
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            PRIMARY KEY (user_id, other_id)
        );
        CREATE TABLE IF NOT EXISTS pinned_messages (
            user_id INTEGER NOT NULL, other_id INTEGER NOT NULL,
            message_id INTEGER NOT NULL,
            PRIMARY KEY (user_id, other_id)
        );
        CREATE TABLE IF NOT EXISTS blocked (
            user_id INTEGER NOT NULL, blocked_id INTEGER NOT NULL,
            PRIMARY KEY (user_id, blocked_id)
        );
        CREATE TABLE IF NOT EXISTS groups (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL, photo_url TEXT,
            created_by INTEGER NOT NULL,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );
        CREATE TABLE IF NOT EXISTS group_members (
            group_id INTEGER NOT NULL, user_id INTEGER NOT NULL,
            joined_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            PRIMARY KEY (group_id, user_id)
        );
        """)
        for sql in [
            "ALTER TABLE messages ADD COLUMN photo_url TEXT",
            "ALTER TABLE messages ADD COLUMN voice_url TEXT",
            "ALTER TABLE messages ADD COLUMN video_url TEXT",
            "ALTER TABLE messages ADD COLUMN reply_to INTEGER",
            "ALTER TABLE messages ADD COLUMN edited INTEGER DEFAULT 0",
            "ALTER TABLE messages ADD COLUMN is_sticker INTEGER DEFAULT 0",
            "ALTER TABLE messages ADD COLUMN group_id INTEGER",
            "ALTER TABLE messages ADD COLUMN file_url TEXT",
            "ALTER TABLE messages ADD COLUMN file_name TEXT",
            "ALTER TABLE messages ADD COLUMN file_size INTEGER DEFAULT 0",
            "ALTER TABLE messages ADD COLUMN geo_lat REAL",
            "ALTER TABLE messages ADD COLUMN geo_lon REAL",
            "ALTER TABLE users ADD COLUMN is_verified INTEGER DEFAULT 0",
            "ALTER TABLE users ADD COLUMN last_seen TIMESTAMP",
            "ALTER TABLE users ADD COLUMN chat_color TEXT DEFAULT ''",
            "ALTER TABLE dialog_states ADD COLUMN label TEXT DEFAULT ''",
            "ALTER TABLE dialog_states ADD COLUMN muted INTEGER DEFAULT 0",
            "ALTER TABLE dialog_states ADD COLUMN wallpaper TEXT DEFAULT ''",
            "ALTER TABLE groups ADD COLUMN photo_url TEXT",
            "ALTER TABLE messages ADD COLUMN expires_at TIMESTAMP",
        ]:
            try:
                db.execute(sql)
            except sqlite3.OperationalError:
                pass


# ═══════════════════════════ USERS ═══════════════════════════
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


def update_name(user_id, first_name, last_name):
    with _conn() as db:
        db.execute("UPDATE users SET first_name = ?, last_name = ? WHERE id = ?",
                   (first_name[:50], last_name[:50], user_id))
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


# ═══════════════════════════ DIALOG STATE ═══════════════════════════
def _get_state(user_id, other_id):
    with _conn() as db:
        cur = db.execute("SELECT * FROM dialog_states WHERE user_id = ? AND other_id = ?",
                         (user_id, other_id))
        r = cur.fetchone()
        return dict(r) if r else {"pinned": 0, "archived": 0, "label": "", "muted": 0, "wallpaper": ""}


def _update_state(user_id, other_id, **kwargs):
    with _conn() as db:
        cur = db.execute("SELECT 1 FROM dialog_states WHERE user_id = ? AND other_id = ?",
                         (user_id, other_id))
        if not cur.fetchone():
            db.execute("INSERT INTO dialog_states (user_id, other_id) VALUES (?,?)", (user_id, other_id))
        sets = ", ".join(f"{k} = ?" for k in kwargs)
        vals = list(kwargs.values()) + [user_id, other_id]
        db.execute(f"UPDATE dialog_states SET {sets} WHERE user_id = ? AND other_id = ?", vals)
        db.commit()


def toggle_pin(uid, oid):
    st = _get_state(uid, oid); v = 0 if st["pinned"] else 1
    _update_state(uid, oid, pinned=v); return {"pinned": bool(v)}


def toggle_archive(uid, oid):
    st = _get_state(uid, oid); v = 0 if st["archived"] else 1
    _update_state(uid, oid, archived=v); return {"archived": bool(v)}


def toggle_mute(uid, oid):
    st = _get_state(uid, oid); v = 0 if st["muted"] else 1
    _update_state(uid, oid, muted=v); return {"muted": bool(v)}


def set_label(uid, oid, label):
    if label not in ("", "important", "work", "personal", "family"):
        label = ""
    _update_state(uid, oid, label=label); return {"label": label}


def set_wallpaper(uid, oid, wp):
    _update_state(uid, oid, wallpaper=wp or ""); return {"wallpaper": wp or ""}


# ═══════════════════════════ DIALOGS ═══════════════════════════
def get_dialogs(user_id, include_archived=False):
    with _conn() as db:
        cur = db.execute("""
            WITH partners AS (
                SELECT CASE WHEN from_user_id = ? THEN to_user_id ELSE from_user_id END AS other_id,
                       MAX(id) AS last_msg_id
                FROM messages
                WHERE group_id IS NULL AND (from_user_id = ? OR to_user_id = ?)
                GROUP BY other_id
            )
            SELECT u.id, u.tg_id, u.username, u.first_name, u.last_name, u.photo_url, u.bio,
                   u.is_verified, u.last_seen,
                   m.text AS last_text, m.photo_url AS last_photo,
                   m.voice_url AS last_voice, m.video_url AS last_video,
                   m.is_sticker AS last_sticker, m.file_url AS last_file,
                   m.from_user_id AS last_from, m.created_at AS last_at,
                   (SELECT COUNT(*) FROM messages
                    WHERE from_user_id = u.id AND to_user_id = ? AND is_read = 0 AND group_id IS NULL) AS unread,
                   COALESCE(ds.pinned, 0) AS pinned,
                   COALESCE(ds.archived, 0) AS archived,
                   COALESCE(ds.label, '') AS label,
                   COALESCE(ds.muted, 0) AS muted,
                   COALESCE(ds.wallpaper, '') AS wallpaper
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
                "last_sticker": r["last_sticker"], "last_file": r["last_file"],
                "last_from": r["last_from"], "last_at": r["last_at"],
                "unread": r["unread"],
                "pinned": bool(r["pinned"]), "archived": bool(r["archived"]),
                "label": r["label"], "muted": bool(r["muted"]), "wallpaper": r["wallpaper"],
            })
        return [d for d in result if d["archived"] == include_archived]


# ═══════════════════════════ MESSAGES ═══════════════════════════
def _attach_reactions(db, user_id, msgs):
    if not msgs: return
    ids = [m["id"] for m in msgs if isinstance(m["id"], int)]
    if not ids: return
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
            "group_id": r["group_id"] if "group_id" in r.keys() else None,
            "text": r["text"] or "",
            "photo_url": r["photo_url"],
            "voice_url": r["voice_url"] if "voice_url" in r.keys() else None,
            "video_url": r["video_url"] if "video_url" in r.keys() else None,
            "file_url": r["file_url"] if "file_url" in r.keys() else None,
            "file_name": r["file_name"] if "file_name" in r.keys() else None,
            "file_size": r["file_size"] if "file_size" in r.keys() else 0,
            "geo_lat": r["geo_lat"] if "geo_lat" in r.keys() else None,
            "geo_lon": r["geo_lon"] if "geo_lon" in r.keys() else None,
            "expires_at": r["expires_at"] if "expires_at" in r.keys() else None,
            "is_sticker": bool(r["is_sticker"]) if "is_sticker" in r.keys() else False,
            "reply_to": r["reply_to"],
            "edited": bool(r["edited"]) if "edited" in r.keys() else False,
            "created_at": r["created_at"], "is_mine": r["from_user_id"] == user_id,
            "is_read": bool(r["is_read"]), "reactions": []}


def get_messages(user_id, other_id, limit=200):
    with _conn() as db:
        cur = db.execute("""
            SELECT * FROM messages
            WHERE group_id IS NULL AND
              ((from_user_id = ? AND to_user_id = ?) OR (from_user_id = ? AND to_user_id = ?))
              AND (expires_at IS NULL OR expires_at > CURRENT_TIMESTAMP)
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
            SELECT * FROM messages WHERE id > ? AND group_id IS NULL
              AND ((from_user_id = ? AND to_user_id = ?) OR (from_user_id = ? AND to_user_id = ?))
              AND (expires_at IS NULL OR expires_at > CURRENT_TIMESTAMP)
            ORDER BY id ASC
        """, (after_id, user_id, other_id, other_id, user_id))
        msgs = [_msg_dict(r, user_id) for r in cur.fetchall()]
        _attach_reactions(db, user_id, msgs)
        db.execute("UPDATE messages SET is_read = 1 WHERE from_user_id = ? AND to_user_id = ? AND is_read = 0",
                   (other_id, user_id))
        db.commit()
        return msgs


def send_message(from_id, to_id, text, photo_url=None, voice_url=None, video_url=None,
                 reply_to=None, is_sticker=False, file_url=None, file_name=None,
                 file_size=0, geo_lat=None, geo_lon=None, expires_in=None):
    expires_at = None
    if expires_in and int(expires_in) > 0:
        expires_at = f"datetime('now', '+{int(expires_in)} seconds')"
    with _conn() as db:
        if expires_at:
            cur = db.execute(
                "INSERT INTO messages (from_user_id, to_user_id, text, photo_url, voice_url, video_url, reply_to, is_sticker, file_url, file_name, file_size, geo_lat, geo_lon, expires_at) "
                f"VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,{expires_at})",
                (from_id, to_id, text or "", photo_url, voice_url, video_url, reply_to,
                 1 if is_sticker else 0, file_url, file_name, file_size or 0, geo_lat, geo_lon))
        else:
            cur = db.execute(
                "INSERT INTO messages (from_user_id, to_user_id, text, photo_url, voice_url, video_url, reply_to, is_sticker, file_url, file_name, file_size, geo_lat, geo_lon) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (from_id, to_id, text or "", photo_url, voice_url, video_url, reply_to,
                 1 if is_sticker else 0, file_url, file_name, file_size or 0, geo_lat, geo_lon))
        db.commit()
        cur = db.execute("SELECT * FROM messages WHERE id = ?", (cur.lastrowid,))
        return _msg_dict(cur.fetchone(), from_id)


def edit_message(uid, mid, new_text):
    with _conn() as db:
        cur = db.execute("SELECT from_user_id FROM messages WHERE id = ?", (mid,))
        row = cur.fetchone()
        if not row or row["from_user_id"] != uid:
            return None
        db.execute("UPDATE messages SET text = ?, edited = 1 WHERE id = ?", (new_text, mid))
        db.commit()
        return {"id": mid, "text": new_text, "edited": True}


def delete_message(uid, mid):
    with _conn() as db:
        cur = db.execute("SELECT from_user_id FROM messages WHERE id = ?", (mid,))
        row = cur.fetchone()
        if not row or row["from_user_id"] != uid:
            return False
        db.execute("DELETE FROM messages WHERE id = ?", (mid,))
        db.execute("DELETE FROM reactions WHERE message_id = ?", (mid,))
        db.commit()
        return True


def toggle_reaction(uid, mid, emoji):
    with _conn() as db:
        cur = db.execute("SELECT emoji FROM reactions WHERE message_id = ? AND user_id = ?", (mid, uid))
        row = cur.fetchone()
        db.execute("DELETE FROM reactions WHERE message_id = ? AND user_id = ?", (mid, uid))
        if not (row and row["emoji"] == emoji):
            db.execute("INSERT INTO reactions (message_id, user_id, emoji) VALUES (?,?,?)", (mid, uid, emoji))
        db.commit()
        cur = db.execute("""
            SELECT emoji, COUNT(*) AS cnt, SUM(CASE WHEN user_id = ? THEN 1 ELSE 0 END) AS mine
            FROM reactions WHERE message_id = ? GROUP BY emoji
        """, (uid, mid))
        return {"reactions": [{"emoji": r["emoji"], "count": r["cnt"], "mine": bool(r["mine"])}
                              for r in cur.fetchall()]}


def get_message_statuses(uid, oid):
    with _conn() as db:
        cur = db.execute("SELECT id, is_read FROM messages WHERE from_user_id = ? AND to_user_id = ?", (uid, oid))
        return {str(r["id"]): bool(r["is_read"]) for r in cur.fetchall()}


def mark_read(uid, oid):
    with _conn() as db:
        db.execute("UPDATE messages SET is_read = 1 WHERE from_user_id = ? AND to_user_id = ? AND is_read = 0",
                   (oid, uid))
        db.commit()


def get_total_unread(uid):
    with _conn() as db:
        cur = db.execute("SELECT COUNT(*) FROM messages WHERE to_user_id = ? AND is_read = 0", (uid,))
        return cur.fetchone()[0]


def search_messages(uid, query, limit=50):
    like = f"%{query}%"
    with _conn() as db:
        cur = db.execute("""
            SELECT m.*, CASE WHEN m.from_user_id = ? THEN m.to_user_id ELSE m.from_user_id END AS other_id
            FROM messages m
            WHERE m.group_id IS NULL AND (m.from_user_id = ? OR m.to_user_id = ?) AND m.text LIKE ?
            ORDER BY m.id DESC LIMIT ?
        """, (uid, uid, uid, like, limit))
        results = []
        for r in cur.fetchall():
            other = get_user_by_id(r["other_id"])
            results.append({
                "id": r["id"], "text": r["text"], "created_at": r["created_at"],
                "from_user_id": r["from_user_id"], "to_user_id": r["to_user_id"],
                "other_id": r["other_id"],
                "other_name": ((other["first_name"] + " " + (other["last_name"] or "")).strip() if other else "?"),
                "other_photo": other["photo_url"] if other else None,
                "is_mine": r["from_user_id"] == uid,
            })
        return results


def get_media(uid, oid):
    with _conn() as db:
        cur = db.execute("""
            SELECT id, photo_url, video_url, voice_url, text, created_at, from_user_id
            FROM messages
            WHERE group_id IS NULL AND ((from_user_id = ? AND to_user_id = ?) OR (from_user_id = ? AND to_user_id = ?))
              AND (photo_url IS NOT NULL OR video_url IS NOT NULL)
            ORDER BY id DESC
        """, (uid, oid, oid, uid))
        return [dict(r) for r in cur.fetchall()]


def get_chat_stats(uid, oid):
    with _conn() as db:
        cur = db.execute("""
            SELECT COUNT(*) AS total,
              SUM(CASE WHEN from_user_id = ? THEN 1 ELSE 0 END) AS mine,
              SUM(CASE WHEN from_user_id = ? THEN 1 ELSE 0 END) AS theirs,
              SUM(CASE WHEN photo_url IS NOT NULL THEN 1 ELSE 0 END) AS photos,
              SUM(CASE WHEN voice_url IS NOT NULL THEN 1 ELSE 0 END) AS voices,
              SUM(CASE WHEN video_url IS NOT NULL THEN 1 ELSE 0 END) AS videos
            FROM messages
            WHERE group_id IS NULL AND ((from_user_id = ? AND to_user_id = ?) OR (from_user_id = ? AND to_user_id = ?))
        """, (uid, oid, uid, oid, oid, uid))
        r = cur.fetchone()
        return dict(r) if r else {"total": 0}


# ═══════════════════════════ PIN / BLOCK ═══════════════════════════
def pin_message(uid, oid, mid):
    with _conn() as db:
        db.execute("DELETE FROM pinned_messages WHERE user_id = ? AND other_id = ?", (uid, oid))
        db.execute("INSERT INTO pinned_messages (user_id, other_id, message_id) VALUES (?,?,?)", (uid, oid, mid))
        db.commit()
    return True


def unpin_message(uid, oid):
    with _conn() as db:
        db.execute("DELETE FROM pinned_messages WHERE user_id = ? AND other_id = ?", (uid, oid))
        db.commit()
    return True


def get_pinned_message(uid, oid):
    with _conn() as db:
        cur = db.execute("SELECT message_id FROM pinned_messages WHERE user_id = ? AND other_id = ?", (uid, oid))
        row = cur.fetchone()
        if not row: return None
        cur = db.execute("SELECT * FROM messages WHERE id = ?", (row["message_id"],))
        r = cur.fetchone()
        return _msg_dict(r, uid) if r else None


def is_blocked(uid, by_uid):
    with _conn() as db:
        cur = db.execute("SELECT 1 FROM blocked WHERE user_id = ? AND blocked_id = ?", (by_uid, uid))
        return cur.fetchone() is not None


def block_user(uid, block_id):
    with _conn() as db:
        cur = db.execute("SELECT 1 FROM blocked WHERE user_id = ? AND blocked_id = ?", (uid, block_id))
        if cur.fetchone():
            db.execute("DELETE FROM blocked WHERE user_id = ? AND blocked_id = ?", (uid, block_id))
            blocked = False
        else:
            db.execute("INSERT INTO blocked (user_id, blocked_id) VALUES (?,?)", (uid, block_id))
            blocked = True
        db.commit()
        return {"blocked": blocked}


# ═══════════════════════════ TYPING ═══════════════════════════
def set_typing(uid, oid):
    with _conn() as db:
        db.execute("""
            INSERT INTO typing (user_id, other_id, updated_at) VALUES (?,?,CURRENT_TIMESTAMP)
            ON CONFLICT(user_id, other_id) DO UPDATE SET updated_at = CURRENT_TIMESTAMP
        """, (uid, oid))
        db.commit()


def is_typing(uid, oid):
    with _conn() as db:
        cur = db.execute("SELECT (julianday('now') - julianday(updated_at)) * 86400 AS diff "
                         "FROM typing WHERE user_id = ? AND other_id = ?", (oid, uid))
        r = cur.fetchone()
        return bool(r and r["diff"] is not None and r["diff"] < 6)


# ═══════════════════════════ GROUPS ═══════════════════════════
def create_group(name, creator_id, member_ids):
    with _conn() as db:
        cur = db.execute("INSERT INTO groups (name, created_by) VALUES (?,?)", (name[:100], creator_id))
        gid = cur.lastrowid
        for uid in set(member_ids) | {creator_id}:
            db.execute("INSERT OR IGNORE INTO group_members (group_id, user_id) VALUES (?,?)", (gid, uid))
        db.commit()
        return {"id": gid, "name": name, "created_by": creator_id}


def get_user_groups(uid):
    with _conn() as db:
        cur = db.execute("""
            SELECT g.id, g.name, g.photo_url, g.created_by, g.created_at,
                   (SELECT COUNT(*) FROM group_members WHERE group_id = g.id) AS members_count,
                   (SELECT MAX(id) FROM messages WHERE group_id = g.id) AS last_msg_id
            FROM groups g
            JOIN group_members gm ON gm.group_id = g.id
            WHERE gm.user_id = ?
            ORDER BY last_msg_id DESC NULLS LAST, g.id DESC
        """, (uid,))
        return [dict(r) for r in cur.fetchall()]


def get_group_by_id(gid):
    with _conn() as db:
        cur = db.execute("SELECT * FROM groups WHERE id = ?", (gid,))
        r = cur.fetchone()
        return dict(r) if r else None


def get_group_members(gid):
    with _conn() as db:
        cur = db.execute("""
            SELECT u.* FROM group_members gm JOIN users u ON u.id = gm.user_id
            WHERE gm.group_id = ? ORDER BY gm.joined_at ASC
        """, (gid,))
        return [_user_dict(r) for r in cur.fetchall()]


def is_group_member(gid, uid):
    with _conn() as db:
        cur = db.execute("SELECT 1 FROM group_members WHERE group_id = ? AND user_id = ?", (gid, uid))
        return cur.fetchone() is not None


def add_group_member(gid, uid):
    with _conn() as db:
        db.execute("INSERT OR IGNORE INTO group_members (group_id, user_id) VALUES (?,?)", (gid, uid))
        db.commit()


def remove_group_member(gid, uid):
    with _conn() as db:
        db.execute("DELETE FROM group_members WHERE group_id = ? AND user_id = ?", (gid, uid))
        db.commit()


def send_group_message(gid, from_id, text, photo_url=None, voice_url=None, video_url=None,
                       reply_to=None, is_sticker=False, file_url=None, file_name=None,
                       file_size=0, geo_lat=None, geo_lon=None):
    with _conn() as db:
        cur = db.execute(
            "INSERT INTO messages (from_user_id, to_user_id, group_id, text, photo_url, voice_url, video_url, reply_to, is_sticker, file_url, file_name, file_size, geo_lat, geo_lon) "
            "VALUES (?,0,?,?,?,?,?,?,?,?,?,?,?,?)",
            (from_id, gid, text or "", photo_url, voice_url, video_url, reply_to,
             1 if is_sticker else 0, file_url, file_name, file_size or 0, geo_lat, geo_lon))
        db.commit()
        cur = db.execute("SELECT * FROM messages WHERE id = ?", (cur.lastrowid,))
        return _msg_dict(cur.fetchone(), from_id)


def get_group_messages(gid, uid, limit=200):
    with _conn() as db:
        cur = db.execute("""
            SELECT m.*, u.first_name AS sender_first_name, u.last_name AS sender_last_name,
                   u.photo_url AS sender_photo
            FROM messages m JOIN users u ON u.id = m.from_user_id
            WHERE m.group_id = ? ORDER BY m.id ASC LIMIT ?
        """, (gid, limit))
        msgs = []
        for r in cur.fetchall():
            d = _msg_dict(r, uid)
            d["sender_name"] = ((r["sender_first_name"] or "") + " " + (r["sender_last_name"] or "")).strip()
            d["sender_photo"] = r["sender_photo"]
            msgs.append(d)
        _attach_reactions(db, uid, msgs)
        return msgs


def get_new_group_messages(gid, uid, after_id):
    with _conn() as db:
        cur = db.execute("""
            SELECT m.*, u.first_name AS sender_first_name, u.last_name AS sender_last_name,
                   u.photo_url AS sender_photo
            FROM messages m JOIN users u ON u.id = m.from_user_id
            WHERE m.group_id = ? AND m.id > ? ORDER BY m.id ASC
        """, (gid, after_id))
        msgs = []
        for r in cur.fetchall():
            d = _msg_dict(r, uid)
            d["sender_name"] = ((r["sender_first_name"] or "") + " " + (r["sender_last_name"] or "")).strip()
            d["sender_photo"] = r["sender_photo"]
            msgs.append(d)
        _attach_reactions(db, uid, msgs)
        return msgs


# ═══════════════════════════ NOTIFY ═══════════════════════════
async def notify(tg_id, text, chat_with=None):
    if not tg_id: return
    kb = None
    if chat_with is not None:
        kb = InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text="💬 Открыть чат",
                                 web_app=WebAppInfo(url=f"{WEBAPP_MENU_URL}&chat={chat_with}"))]])
    try:
        await bot.send_message(tg_id, text, disable_web_page_preview=True, reply_markup=kb)
    except Exception as e:
        logging.warning(f"notify failed: {e}")


# ═══════════════════════════ API HELPERS ═══════════════════════════
def jr(data, status=200):
    return web.json_response(data, status=status, dumps=lambda x: json.dumps(x, ensure_ascii=False))


async def current_user(request):
    init_data = request.headers.get("X-Init-Data", "")
    parsed = verify_init_data(init_data, BOT_TOKEN)
    if not parsed: return None
    user_json = parsed.get("user")
    if not user_json: return None
    u = json.loads(user_json)
    return get_or_create_user(u["id"], u.get("username", ""), u.get("first_name", ""),
                              u.get("last_name", ""), u.get("photo_url", ""))


async def _upload(request, field_name, max_mb, ok_exts, resp_key, default_ext, keep_name=False):
    user = await current_user(request)
    if not user: return jr({"error": "unauthorized"}, 401)
    reader = await request.multipart()
    field = await reader.next()
    if not field or field.name != field_name:
        return jr({"error": f"field '{field_name}' expected"}, 400)
    orig_name = (field.filename or "file")[:100] if keep_name else None
    ext = default_ext
    if field.filename and "." in field.filename:
        ext = field.filename.rsplit(".", 1)[-1].lower()[:8]
    if ext not in ok_exts: ext = default_ext
    fname = f"{uuid.uuid4().hex}.{ext}"
    fpath = os.path.join(UPLOAD_DIR, fname)
    size = 0
    with open(fpath, "wb") as f:
        while True:
            chunk = await field.read_chunk()
            if not chunk: break
            size += len(chunk)
            if size > max_mb * 1024 * 1024:
                f.close(); os.remove(fpath)
                return jr({"error": f"too large (max {max_mb} MB)"}, 413)
            f.write(chunk)
    result = {resp_key: f"/uploads/{fname}"}
    if keep_name:
        result["file_name"] = orig_name
        result["file_size"] = size
    return jr(result)


# ═══════════════════════════ API ═══════════════════════════
async def api_me(request):
    user = await current_user(request)
    if not user: return jr({"error": "unauthorized"}, 401)
    touch_presence(user["id"])
    user["unread"] = get_total_unread(user["id"])
    return jr({"user": user})


async def api_update_bio(request):
    user = await current_user(request)
    if not user: return jr({"error": "unauthorized"}, 401)
    data = await request.json()
    update_bio(user["id"], (data.get("bio") or "").strip())
    return jr({"ok": True})


async def api_update_name(request):
    user = await current_user(request)
    if not user: return jr({"error": "unauthorized"}, 401)
    data = await request.json()
    update_name(user["id"], (data.get("first_name") or "").strip(), (data.get("last_name") or "").strip())
    return jr({"ok": True})


async def api_set_chat_color(request):
    user = await current_user(request)
    if not user: return jr({"error": "unauthorized"}, 401)
    data = await request.json()
    color = (data.get("color") or "").strip()
    update_chat_color(user["id"], color)
    return jr({"ok": True, "color": color})


async def api_dialogs(request):
    user = await current_user(request)
    if not user: return jr({"error": "unauthorized"}, 401)
    return jr({"dialogs": get_dialogs(user["id"], request.query.get("archived") == "1")})


async def api_pin_dialog(request):
    user = await current_user(request)
    if not user: return jr({"error": "unauthorized"}, 401)
    return jr(toggle_pin(user["id"], int(request.match_info["user_id"])))


async def api_archive_dialog(request):
    user = await current_user(request)
    if not user: return jr({"error": "unauthorized"}, 401)
    return jr(toggle_archive(user["id"], int(request.match_info["user_id"])))


async def api_mute_dialog(request):
    user = await current_user(request)
    if not user: return jr({"error": "unauthorized"}, 401)
    return jr(toggle_mute(user["id"], int(request.match_info["user_id"])))


async def api_label_dialog(request):
    user = await current_user(request)
    if not user: return jr({"error": "unauthorized"}, 401)
    data = await request.json()
    return jr(set_label(user["id"], int(request.match_info["user_id"]), (data.get("label") or "").strip()))


async def api_wallpaper_dialog(request):
    user = await current_user(request)
    if not user: return jr({"error": "unauthorized"}, 401)
    data = await request.json()
    return jr(set_wallpaper(user["id"], int(request.match_info["user_id"]), (data.get("wallpaper") or "").strip()))


async def api_messages(request):
    user = await current_user(request)
    if not user: return jr({"error": "unauthorized"}, 401)
    other = get_user_by_id(int(request.match_info["user_id"]))
    if not other: return jr({"error": "user not found"}, 404)
    return jr({"user": _user_dict(other), "messages": get_messages(user["id"], other["id"])})


async def api_send_message(request):
    user = await current_user(request)
    if not user: return jr({"error": "unauthorized"}, 401)
    to_id = int(request.match_info["user_id"])
    data = await request.json()
    text = (data.get("text") or "").strip()
    photo_url = data.get("photo_url")
    voice_url = data.get("voice_url")
    video_url = data.get("video_url")
    reply_to = data.get("reply_to")
    is_sticker = bool(data.get("is_sticker"))
    file_url = data.get("file_url")
    file_name = data.get("file_name")
    file_size = int(data.get("file_size") or 0)
    geo_lat = data.get("geo_lat")
    geo_lon = data.get("geo_lon")
    expires_in = data.get("expires_in")
    if not any([text, photo_url, voice_url, video_url, file_url, geo_lat is not None]):
        return jr({"error": "empty message"}, 400)
    if len(text) > 4000: return jr({"error": "too long"}, 400)
    cleanup_expired_messages()
    msg = send_message(user["id"], to_id, text, photo_url, voice_url, video_url, reply_to, is_sticker,
                       file_url, file_name, file_size, geo_lat, geo_lon, expires_in=expires_in)
    await ws_broadcast([user["id"], to_id], "message", {"message": msg, "chat_id": to_id if to_id != user["id"] else user["id"], "from_id": user["id"]})
    target = get_user_by_id(to_id)
    if not target or to_id == user["id"]:
        return jr({"message": msg})
    st = _get_state(to_id, user["id"])
    if st["muted"]: return jr({"message": msg})
    if is_sticker: preview = "⭐ Стикер"
    elif video_url: preview = "🎬 Кружок"
    elif voice_url: preview = "🎤 Голосовое"
    elif file_url: preview = "📎 Файл"
    elif geo_lat is not None: preview = "📍 Геолокация"
    elif photo_url and not text: preview = "📷 Фото"
    else: preview = "💬 Новое сообщение"
    await notify(target["tg_id"], f"💬 <b>{user['first_name'] or 'Кто-то'}</b>\n{preview}", chat_with=user["id"])
    return jr({"message": msg})



async def api_new_messages(request):
    user = await current_user(request)
    if not user: return jr({"error": "unauthorized"}, 401)
    other_id = int(request.match_info["user_id"])
    after_id = int(request.query.get("after", "0"))
    return jr({"messages": get_new_messages(user["id"], other_id, after_id)})


async def api_message_statuses(request):
    user = await current_user(request)
    if not user: return jr({"error": "unauthorized"}, 401)
    return jr({"statuses": get_message_statuses(user["id"], int(request.match_info["user_id"]))})


async def api_mark_read(request):
    user = await current_user(request)
    if not user: return jr({"error": "unauthorized"}, 401)
    mark_read(user["id"], int(request.match_info["user_id"]))
    return jr({"ok": True})


async def api_delete_message(request):
    user = await current_user(request)
    if not user: return jr({"error": "unauthorized"}, 401)
    mid = int(request.match_info["message_id"])
    return jr({"ok": True}) if delete_message(user["id"], mid) else jr({"error": "not found"}, 403)


async def api_edit_message(request):
    user = await current_user(request)
    if not user: return jr({"error": "unauthorized"}, 401)
    mid = int(request.match_info["message_id"])
    data = await request.json()
    text = (data.get("text") or "").strip()
    if not text or len(text) > 4000: return jr({"error": "bad text"}, 400)
    result = edit_message(user["id"], mid, text)
    return jr(result) if result else jr({"error": "not found"}, 403)


async def api_react(request):
    user = await current_user(request)
    if not user: return jr({"error": "unauthorized"}, 401)
    mid = int(request.match_info["message_id"])
    data = await request.json()
    result = toggle_reaction(user["id"], mid, (data.get("emoji") or "❤️").strip()[:4])
    # notify peers if we can resolve chat
    try:
        with _conn() as db:
            cur = db.execute("SELECT from_user_id, to_user_id, group_id FROM messages WHERE id = ?", (mid,))
            row = cur.fetchone()
            if row and not row["group_id"]:
                peers = [row["from_user_id"], row["to_user_id"]]
                await ws_broadcast(peers, "reaction", {"message_id": mid, "reactions": result["reactions"]})
    except Exception:
        pass
    return jr(result)


async def api_typing(request):
    user = await current_user(request)
    if not user: return jr({"error": "unauthorized"}, 401)
    set_typing(user["id"], int(request.match_info["user_id"]))
    return jr({"ok": True})


async def api_is_typing(request):
    user = await current_user(request)
    if not user: return jr({"error": "unauthorized"}, 401)
    return jr({"typing": is_typing(user["id"], int(request.match_info["user_id"]))})


async def api_pin_message(request):
    user = await current_user(request)
    if not user: return jr({"error": "unauthorized"}, 401)
    oid = int(request.match_info["user_id"])
    data = await request.json()
    mid = data.get("message_id")
    if mid is None: return jr(unpin_message(user["id"], oid))
    return jr({"ok": pin_message(user["id"], oid, int(mid))})


async def api_get_pinned(request):
    user = await current_user(request)
    if not user: return jr({"error": "unauthorized"}, 401)
    return jr({"pinned": get_pinned_message(user["id"], int(request.match_info["user_id"]))})


async def api_block(request):
    user = await current_user(request)
    if not user: return jr({"error": "unauthorized"}, 401)
    return jr(block_user(user["id"], int(request.match_info["user_id"])))


async def api_search_messages(request):
    user = await current_user(request)
    if not user: return jr({"error": "unauthorized"}, 401)
    q = (request.query.get("q") or "").strip()
    if len(q) < 2: return jr({"results": []})
    return jr({"results": search_messages(user["id"], q)})


async def api_media(request):
    user = await current_user(request)
    if not user: return jr({"error": "unauthorized"}, 401)
    return jr({"media": get_media(user["id"], int(request.match_info["user_id"]))})


async def api_chat_stats(request):
    user = await current_user(request)
    if not user: return jr({"error": "unauthorized"}, 401)
    return jr({"stats": get_chat_stats(user["id"], int(request.match_info["user_id"]))})


async def api_users(request):
    user = await current_user(request)
    if not user: return jr({"error": "unauthorized"}, 401)
    return jr({"users": get_users_list(user["id"])})


async def api_search_users(request):
    user = await current_user(request)
    if not user: return jr({"error": "unauthorized"}, 401)
    q = (request.query.get("q") or "").strip()
    if len(q) < 2: return jr({"users": []})
    return jr({"users": search_users(user["id"], q)})


async def api_user_detail(request):
    user = await current_user(request)
    if not user: return jr({"error": "unauthorized"}, 401)
    target = get_user_by_id(int(request.match_info["user_id"]))
    if not target: return jr({"error": "not found"}, 404)
    return jr({"user": _user_dict(target)})


async def api_upload_photo(request):
    return await _upload(request, "photo", 5, ("jpg","jpeg","png","gif","webp"), "photo_url", "jpg")


async def api_upload_voice(request):
    return await _upload(request, "voice", 10, ("webm","ogg","mp3","m4a","wav"), "voice_url", "webm")


async def api_upload_video(request):
    return await _upload(request, "video", 20, ("webm","mp4","mov"), "video_url", "webm")


async def api_upload_file(request):
    return await _upload(request, "file", 50, ("pdf","doc","docx","xls","xlsx","ppt","pptx","zip","rar","7z","tar","gz","txt","md","csv","json","mp3","wav","mp4","mov","bin"), "file_url", "bin", keep_name=True)


async def api_og_preview(request):
    user = await current_user(request)
    if not user: return jr({"error": "unauthorized"}, 401)
    url = (request.query.get("url") or "").strip()
    if not url.startswith(("http://", "https://")):
        return jr({"error": "bad url"}, 400)
    try:
        import aiohttp as ah
        async with ah.ClientSession(timeout=ah.ClientTimeout(total=6)) as s:
            async with s.get(url, allow_redirects=True, headers={"User-Agent": "Mozilla/5.0"}) as r:
                if r.status >= 400: return jr({"error": "fetch failed"}, 400)
                html = (await r.text(errors="ignore"))[:50000]
    except Exception as e:
        return jr({"error": str(e)}, 400)
    def meta(prop):
        m = re.search(rf'<meta[^>]+(?:property|name)=["\']{re.escape(prop)}["\'][^>]+content=["\']([^"\']+)["\']', html, re.I)
        if not m:
            m = re.search(rf'<meta[^>]+content=["\']([^"\']+)["\'][^>]+(?:property|name)=["\']{re.escape(prop)}["\']', html, re.I)
        return m.group(1) if m else None
    title = meta("og:title") or (re.search(r"<title[^>]*>(.*?)</title>", html, re.I | re.S) or [None, None])[1]
    desc = meta("og:description") or meta("description")
    image = meta("og:image")
    site = meta("og:site_name")
    return jr({"title": (title or "").strip()[:200], "desc": (desc or "").strip()[:300],
               "image": image, "site": (site or "").strip()[:100], "url": url})


# Groups API
async def api_groups(request):
    user = await current_user(request)
    if not user: return jr({"error": "unauthorized"}, 401)
    groups = get_user_groups(user["id"])
    for g in groups:
        g["members"] = get_group_members(g["id"])
    return jr({"groups": groups})


async def api_create_group(request):
    user = await current_user(request)
    if not user: return jr({"error": "unauthorized"}, 401)
    data = await request.json()
    name = (data.get("name") or "").strip()
    members = data.get("members") or []
    if not name: return jr({"error": "name required"}, 400)
    if not isinstance(members, list): members = []
    members = [int(x) for x in members if str(x).isdigit()]
    if len(members) > 9: return jr({"error": "max 9 members"}, 400)
    return jr({"group": create_group(name, user["id"], members)})


async def api_group_messages(request):
    user = await current_user(request)
    if not user: return jr({"error": "unauthorized"}, 401)
    gid = int(request.match_info["group_id"])
    if not is_group_member(gid, user["id"]): return jr({"error": "not a member"}, 403)
    return jr({"messages": get_group_messages(gid, user["id"])})


async def api_group_send(request):
    user = await current_user(request)
    if not user: return jr({"error": "unauthorized"}, 401)
    gid = int(request.match_info["group_id"])
    if not is_group_member(gid, user["id"]): return jr({"error": "not a member"}, 403)
    data = await request.json()
    msg = send_group_message(gid, user["id"], (data.get("text") or "").strip(),
                             data.get("photo_url"), data.get("voice_url"), data.get("video_url"),
                             data.get("reply_to"), bool(data.get("is_sticker")),
                             data.get("file_url"), data.get("file_name"), int(data.get("file_size") or 0),
                             data.get("geo_lat"), data.get("geo_lon"))
    g = get_group_by_id(gid)
    members = get_group_members(gid)
    name = user["first_name"] or "Кто-то"
    gname = g["name"] if g else "Группа"
    if data.get("video_url"): preview = "🎬 Кружок"
    elif data.get("voice_url"): preview = "🎤 Голосовое"
    elif data.get("file_url"): preview = "📎 Файл"
    elif data.get("geo_lat") is not None: preview = "📍 Геолокация"
    elif data.get("photo_url"): preview = "📷 Фото"
    elif data.get("is_sticker"): preview = "⭐ Стикер"
    else: preview = "💬 Новое сообщение"
    for m in members:
        if m["id"] == user["id"]: continue
        st = _get_state(m["id"], -gid)
        if st["muted"]: continue
        await notify(m["tg_id"], f"👥 <b>{gname}</b>\n<b>{name}</b>: {preview}")
    return jr({"message": msg})


async def api_group_new_messages(request):
    user = await current_user(request)
    if not user: return jr({"error": "unauthorized"}, 401)
    gid = int(request.match_info["group_id"])
    if not is_group_member(gid, user["id"]): return jr({"error": "not a member"}, 403)
    after_id = int(request.query.get("after", "0"))
    return jr({"messages": get_new_group_messages(gid, user["id"], after_id)})


async def api_group_detail(request):
    user = await current_user(request)
    if not user: return jr({"error": "unauthorized"}, 401)
    gid = int(request.match_info["group_id"])
    if not is_group_member(gid, user["id"]): return jr({"error": "not a member"}, 403)
    g = get_group_by_id(gid)
    if not g: return jr({"error": "not found"}, 404)
    return jr({"group": g, "members": get_group_members(gid)})


async def api_group_leave(request):
    user = await current_user(request)
    if not user: return jr({"error": "unauthorized"}, 401)
    remove_group_member(int(request.match_info["group_id"]), user["id"])
    return jr({"ok": True})


async def api_group_add_member(request):
    user = await current_user(request)
    if not user: return jr({"error": "unauthorized"}, 401)
    gid = int(request.match_info["group_id"])
    if not is_group_member(gid, user["id"]): return jr({"error": "not a member"}, 403)
    if len(get_group_members(gid)) >= 10: return jr({"error": "group is full"}, 400)
    data = await request.json()
    uid = data.get("user_id")
    if not uid: return jr({"error": "user_id required"}, 400)
    add_group_member(gid, int(uid))
    return jr({"ok": True, "members": get_group_members(gid)})


async def api_group_rename(request):
    user = await current_user(request)
    if not user: return jr({"error": "unauthorized"}, 401)
    gid = int(request.match_info["group_id"])
    if not is_group_member(gid, user["id"]): return jr({"error": "not a member"}, 403)
    data = await request.json()
    name = (data.get("name") or "").strip()
    if not name or len(name) > 60: return jr({"error": "bad name"}, 400)
    with _conn() as db:
        db.execute("UPDATE groups SET name = ? WHERE id = ?", (name, gid))
        db.commit()
    return jr({"ok": True, "name": name})


async def api_group_avatar(request):
    user = await current_user(request)
    if not user: return jr({"error": "unauthorized"}, 401)
    gid = int(request.match_info["group_id"])
    if not is_group_member(gid, user["id"]): return jr({"error": "not a member"}, 403)
    data = await request.json()
    photo_url = (data.get("photo_url") or "").strip()
    with _conn() as db:
        db.execute("UPDATE groups SET photo_url = ? WHERE id = ?", (photo_url or None, gid))
        db.commit()
    return jr({"ok": True, "photo_url": photo_url})


async def api_group_kick(request):
    user = await current_user(request)
    if not user: return jr({"error": "unauthorized"}, 401)
    gid = int(request.match_info["group_id"])
    if not is_group_member(gid, user["id"]): return jr({"error": "not a member"}, 403)
    data = await request.json()
    target = int(data.get("user_id") or 0)
    if not target: return jr({"error": "user_id required"}, 400)
    if target == user["id"]: return jr({"error": "cannot kick yourself"}, 400)
    remove_group_member(gid, target)
    return jr({"ok": True, "members": get_group_members(gid)})


async def api_group_pin(request):
    user = await current_user(request)
    if not user: return jr({"error": "unauthorized"}, 401)
    gid = int(request.match_info["group_id"])
    if not is_group_member(gid, user["id"]): return jr({"error": "not a member"}, 403)
    data = await request.json()
    mid = data.get("message_id")
    with _conn() as db:
        db.execute("DELETE FROM pinned_messages WHERE user_id = 0 AND other_id = ?", (gid,))
        if mid is not None:
            db.execute("INSERT INTO pinned_messages (user_id, other_id, message_id) VALUES (0, ?, ?)", (gid, int(mid)))
        db.commit()
    return jr({"ok": True})


async def api_group_pinned(request):
    user = await current_user(request)
    if not user: return jr({"error": "unauthorized"}, 401)
    gid = int(request.match_info["group_id"])
    if not is_group_member(gid, user["id"]): return jr({"error": "not a member"}, 403)
    with _conn() as db:
        cur = db.execute("SELECT message_id FROM pinned_messages WHERE user_id = 0 AND other_id = ?", (gid,))
        row = cur.fetchone()
        if not row: return jr({"pinned": None})
        cur = db.execute("SELECT * FROM messages WHERE id = ?", (row["message_id"],))
        r = cur.fetchone()
        return jr({"pinned": _msg_dict(r, user["id"]) if r else None})





def clear_chat(uid, oid):
    """Delete all messages in a 1:1 chat for both sides (shared history)."""
    with _conn() as db:
        db.execute("""
            DELETE FROM messages WHERE group_id IS NULL AND
            ((from_user_id = ? AND to_user_id = ?) OR (from_user_id = ? AND to_user_id = ?))
        """, (uid, oid, oid, uid))
        db.execute("DELETE FROM pinned_messages WHERE (user_id = ? AND other_id = ?) OR (user_id = ? AND other_id = ?)",
                   (uid, oid, oid, uid))
        db.commit()
    return True


def forward_message(uid, mid, to_id):
    """Copy a message to another dialog as a new message from uid."""
    with _conn() as db:
        cur = db.execute("SELECT * FROM messages WHERE id = ?", (mid,))
        row = cur.fetchone()
        if not row:
            return None
        # only if uid is participant
        if row["group_id"]:
            # allow if member
            pass
        else:
            if row["from_user_id"] != uid and row["to_user_id"] != uid:
                return None
        cur = db.execute(
            "INSERT INTO messages (from_user_id, to_user_id, text, photo_url, voice_url, video_url, is_sticker, file_url, file_name, file_size, geo_lat, geo_lon) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (uid, to_id, row["text"] or "", row["photo_url"], row["voice_url"], row["video_url"],
             row["is_sticker"] if "is_sticker" in row.keys() else 0,
             row["file_url"] if "file_url" in row.keys() else None,
             row["file_name"] if "file_name" in row.keys() else None,
             row["file_size"] if "file_size" in row.keys() else 0,
             row["geo_lat"] if "geo_lat" in row.keys() else None,
             row["geo_lon"] if "geo_lon" in row.keys() else None))
        db.commit()
        cur = db.execute("SELECT * FROM messages WHERE id = ?", (cur.lastrowid,))
        return _msg_dict(cur.fetchone(), uid)


def touch_presence(uid):
    with _conn() as db:
        db.execute("UPDATE users SET last_seen = CURRENT_TIMESTAMP WHERE id = ?", (uid,))
        db.commit()


def get_online_users(uid, limit=30):
    with _conn() as db:
        cur = db.execute("""
            SELECT * FROM users WHERE id != ?
              AND last_seen IS NOT NULL
              AND datetime(last_seen) > datetime('now', '-2 minutes')
            ORDER BY last_seen DESC LIMIT ?
        """, (uid, limit))
        return [_user_dict(r) for r in cur.fetchall()]


def delete_chat_for_me(uid, oid):
    """Archive + clear local pin; soft approach: archive dialog."""
    _update_state(uid, oid, archived=1)
    return True





async def api_clear_chat(request):
    user = await current_user(request)
    if not user: return jr({"error": "unauthorized"}, 401)
    oid = int(request.match_info["user_id"])
    clear_chat(user["id"], oid)
    await ws_broadcast([user["id"], oid], "chat_cleared", {"chat_id": oid})
    return jr({"ok": True})


async def api_forward(request):
    user = await current_user(request)
    if not user: return jr({"error": "unauthorized"}, 401)
    data = await request.json()
    mid = int(data.get("message_id") or 0)
    to_id = int(data.get("to_user_id") or 0)
    if not mid or not to_id:
        return jr({"error": "message_id and to_user_id required"}, 400)
    msg = forward_message(user["id"], mid, to_id)
    if not msg:
        return jr({"error": "not found"}, 404)
    await ws_broadcast([user["id"], to_id], "message", {"message": msg, "from_id": user["id"]})
    target = get_user_by_id(to_id)
    if target and to_id != user["id"]:
        st = _get_state(to_id, user["id"])
        if not st["muted"]:
            await notify(target["tg_id"], f"💬 <b>{user['first_name'] or 'Кто-то'}</b>\n↪️ Переслано", chat_with=user["id"])
    return jr({"message": msg})


async def api_presence(request):
    user = await current_user(request)
    if not user: return jr({"error": "unauthorized"}, 401)
    touch_presence(user["id"])
    return jr({"ok": True, "online": get_online_users(user["id"])})


async def api_online(request):
    user = await current_user(request)
    if not user: return jr({"error": "unauthorized"}, 401)
    return jr({"users": get_online_users(user["id"])})



async def api_ws(request):
    init_data = request.query.get("initData") or request.headers.get("X-Init-Data", "")
    parsed = verify_init_data(init_data, BOT_TOKEN)
    if not parsed:
        return jr({"error": "unauthorized"}, 401)
    user_json = parsed.get("user")
    if not user_json:
        return jr({"error": "unauthorized"}, 401)
    u = json.loads(user_json)
    user = get_or_create_user(u["id"], u.get("username", ""), u.get("first_name", ""),
                              u.get("last_name", ""), u.get("photo_url", ""))
    ws = web.WebSocketResponse(heartbeat=25)
    await ws.prepare(request)
    uid = user["id"]
    ws_clients.setdefault(uid, set()).add(ws)
    try:
        await ws.send_str(json.dumps({"event": "hello", "data": {"user_id": uid}}))
        async for msg in ws:
            if msg.type == web.WSMsgType.TEXT:
                try:
                    data = json.loads(msg.data)
                    if data.get("event") == "ping":
                        await ws.send_str(json.dumps({"event": "pong"}))
                    elif data.get("event") == "typing":
                        oid = int(data.get("to") or 0)
                        if oid:
                            set_typing(uid, oid)
                            await ws_broadcast([oid], "typing", {"from": uid})
                except Exception:
                    pass
            elif msg.type in (web.WSMsgType.ERROR, web.WSMsgType.CLOSE):
                break
    finally:
        ws_clients.get(uid, set()).discard(ws)
    return ws


# BOT
def open_app_kb():
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="💬 Открыть Knot", web_app=WebAppInfo(url=WEBAPP_MENU_URL))]])


@dp.message(CommandStart())
async def cmd_start(msg: Message):
    await msg.answer(
        f"Привет, <b>{msg.from_user.first_name or 'друг'}</b>! 👋\n\n"
        f"<b>💬 Knot</b> — тихий мессенджер внутри Telegram.\n"
        f"🔒 Все сообщения шифруются.\n\n"
        f"Нажми кнопку, чтобы открыть 👇",
        reply_markup=open_app_kb())


@dp.message(Command("help"))
async def cmd_help(msg: Message):
    await msg.answer("<b>Что умеет Knot:</b>\n\n• Личные чаты\n• Группы до 10 человек\n• Голосовые и кружки\n• Файлы, фото, геолокация\n• Шифрование текста\n• OG-превью ссылок\n\nОткрыть: /start")


@dp.message(Command("about"))
async def cmd_about(msg: Message):
    await msg.answer("💬 <b>Knot</b>\n<i>Tie your world together</i>\n\n🔒 Сквозное шифрование текста.")


NO_CACHE_HEADERS = {"Cache-Control": "no-store, no-cache, must-revalidate, max-age=0",
                    "Pragma": "no-cache", "Expires": "0"}


async def on_startup(app):
    init_db()
    async def _cleaner():
        import asyncio
        while True:
            try:
                cleanup_expired_messages()
            except Exception:
                pass
            await asyncio.sleep(20)
    import asyncio
    asyncio.create_task(_cleaner())
    logging.info("🗄️ БД инициализирована")
    webhook_url = f"{WEBAPP_URL.rstrip('/')}{WEBHOOK_PATH}"
    await bot.set_webhook(url=webhook_url, secret_token=WEBHOOK_SECRET, drop_pending_updates=True)
    try:
        await bot.set_chat_menu_button(menu_button=MenuButtonWebApp(
            text="Открыть Knot", web_app=WebAppInfo(url=WEBAPP_MENU_URL)))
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
    app = web.Application(client_max_size=60 * 1024 * 1024)
    handler = SimpleRequestHandler(dispatcher=dp, bot=bot, secret_token=WEBHOOK_SECRET)
    handler.register(app, path=WEBHOOK_PATH)
    setup_application(app, dp, bot=bot)

    r = app.router
    r.add_get("/api/me", api_me)
    r.add_post("/api/me/bio", api_update_bio)
    r.add_post("/api/me/name", api_update_name)
    r.add_post("/api/me/chat-color", api_set_chat_color)
    r.add_get("/api/dialogs", api_dialogs)
    r.add_post("/api/dialogs/{user_id}/pin", api_pin_dialog)
    r.add_post("/api/dialogs/{user_id}/archive", api_archive_dialog)
    r.add_post("/api/dialogs/{user_id}/mute", api_mute_dialog)
    r.add_post("/api/dialogs/{user_id}/label", api_label_dialog)
    r.add_post("/api/dialogs/{user_id}/wallpaper", api_wallpaper_dialog)
    r.add_get("/api/messages/{user_id}", api_messages)
    r.add_post("/api/messages/{user_id}", api_send_message)
    r.add_get("/api/messages/{user_id}/new", api_new_messages)
    r.add_get("/api/messages/{user_id}/statuses", api_message_statuses)
    r.add_post("/api/messages/{user_id}/read", api_mark_read)
    r.add_post("/api/messages/{user_id}/pin", api_pin_message)
    r.add_get("/api/messages/{user_id}/pinned", api_get_pinned)
    r.add_delete("/api/messages/{message_id}", api_delete_message)
    r.add_patch("/api/messages/{message_id}", api_edit_message)
    r.add_post("/api/messages/{message_id}/react", api_react)
    r.add_post("/api/typing/{user_id}", api_typing)
    r.add_get("/api/typing/{user_id}", api_is_typing)
    r.add_get("/api/search-messages", api_search_messages)
    r.add_post("/api/upload", api_upload_photo)
    r.add_post("/api/upload-voice", api_upload_voice)
    r.add_post("/api/upload-video", api_upload_video)
    r.add_post("/api/upload-file", api_upload_file)
    r.add_get("/api/og-preview", api_og_preview)
    r.add_get("/api/users", api_users)
    r.add_get("/api/search", api_search_users)
    r.add_get("/api/users/{user_id}", api_user_detail)
    r.add_post("/api/users/{user_id}/block", api_block)
    r.add_get("/api/users/{user_id}/media", api_media)
    r.add_get("/api/users/{user_id}/stats", api_chat_stats)
    r.add_post("/api/messages/{user_id}/clear", api_clear_chat)
    r.add_post("/api/forward", api_forward)
    r.add_post("/api/presence", api_presence)
    r.add_get("/api/online", api_online)
    r.add_get("/api/groups", api_groups)
    r.add_post("/api/groups", api_create_group)
    r.add_get("/api/groups/{group_id}", api_group_detail)
    r.add_get("/api/groups/{group_id}/messages", api_group_messages)
    r.add_post("/api/groups/{group_id}/messages", api_group_send)
    r.add_get("/api/groups/{group_id}/new", api_group_new_messages)
    r.add_post("/api/groups/{group_id}/members", api_group_add_member)
    r.add_post("/api/groups/{group_id}/leave", api_group_leave)
    r.add_post("/api/groups/{group_id}/rename", api_group_rename)
    r.add_post("/api/groups/{group_id}/avatar", api_group_avatar)
    r.add_post("/api/groups/{group_id}/kick", api_group_kick)
    r.add_post("/api/groups/{group_id}/pin", api_group_pin)
    r.add_get("/api/groups/{group_id}/pinned", api_group_pinned)
    r.add_get("/api/ws", api_ws)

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

    r.add_get("/", index)
    r.add_get("/favicon.ico", favicon)
    r.add_static("/uploads/", path=UPLOAD_DIR, name="uploads")

    app.on_startup.append(on_startup)
    app.on_shutdown.append(on_shutdown)
    return app


if __name__ == "__main__":
    web.run_app(create_app(), host="0.0.0.0", port=PORT)
