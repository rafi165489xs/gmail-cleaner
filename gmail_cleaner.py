#!/usr/bin/env python3
"""
LOKI - Gmail Cleaner
শুধু নিজের Gmail-এর users্য। অ্যাপ পাসওয়ার্ড কোথাও সেভ হয় না।

ব্যবহার:
  python3 gmail_cleaner.py
  তারপর: http://localhost:8765

মুছবে - কার্ডে যা বেছে নেবে তাই:
  Inbox, Sent, Spam, Chats - এই 4টা, তারপর Trash স্থায়ীভাবে খালি হবে।
"""

import imaplib
import gzip
import hashlib
import html
import json
import os
import re
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

# Render-এর মতো হোস্টিংয়ে PORT এনভায়রনমেন্ট থেকে আসে, তখন 0.0.0.0-তে শুনতে হয়।
# লোকালে PORT না থাকলে আগের মতো 127.0.0.1:8765-তে চলবে।
PORT = int(os.environ.get("PORT", 8765))
HOST = "0.0.0.0" if "PORT" in os.environ else "127.0.0.1"

# সাইটের দরজার পাসওয়ার্ড। Render-এর Environment-এ ACCESS_PASSWORD বসালে
# পাসওয়ার্ড ছাড়া কেউ টুলটা ব্যবহার করতে পারবে না। না বসালে সাইট খোলা থাকবে।
ACCESS_PASSWORD = os.environ.get("ACCESS_PASSWORD", "")

# Admin panel: Render-এর Environment-এ ADMIN_PASSWORD বসালে user login চালু হবে।
# Admin /admin পেজ থেকে user বানাতে পারবে, user login করে টুলটা ব্যবহার করবে।
ADMIN_PASSWORD = os.environ.get("ADMIN_PASSWORD", "")
USERS_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "users.json")
HISTORY_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "history.json")
# স্থায়ী storage: Render Environment-এ DATABASE_URL (Postgres) বসালে user/history
# database-এ থাকবে, redeploy/restart-এ মুছবে না। না বসালে আগের মতো ফাইলে থাকবে।
DATABASE_URL = os.environ.get("DATABASE_URL", "")


_DB_LOCK = threading.Lock()
_DB_CONN = None


def _db_connection():
    # একটাই connection বারবার ব্যবহার: প্রতিবার নতুন করে connect করলে
    # (TLS + login) প্রতিটা page-এ কয়েক সেকেন্ড লেগে যেত।
    global _DB_CONN
    if _DB_CONN is not None and not _DB_CONN.closed:
        return _DB_CONN
    import psycopg
    _DB_CONN = psycopg.connect(DATABASE_URL, connect_timeout=10, autocommit=True)
    with _DB_CONN.cursor() as cur:
        cur.execute("CREATE TABLE IF NOT EXISTS loki_kv (key TEXT PRIMARY KEY, value JSONB NOT NULL)")
    return _DB_CONN


def _db_run(fn):
    # connection মরে গেলে একবার নতুন করে connect করে আবার চেষ্টা
    global _DB_CONN
    with _DB_LOCK:
        try:
            return fn(_db_connection())
        except Exception:
            try:
                if _DB_CONN is not None:
                    _DB_CONN.close()
            except Exception:
                pass
            _DB_CONN = None
            return fn(_db_connection())


def _db_get(key):
    if not DATABASE_URL:
        return None
    def _q(conn):
        with conn.cursor() as cur:
            cur.execute("SELECT value FROM loki_kv WHERE key = %s", (key,))
            row = cur.fetchone()
        return row[0] if row else None
    return _db_run(_q)


def _db_set(key, value):
    if not DATABASE_URL:
        return False
    from psycopg.types.json import Jsonb
    def _q(conn):
        with conn.cursor() as cur:
            cur.execute(
                "INSERT INTO loki_kv (key, value) VALUES (%s, %s) "
                "ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value",
                (key, Jsonb(value)),
            )
        return True
    return _db_run(_q)


# users/history অল্প সময় cache: একই request-এ বারবার database-এ যাওয়া বন্ধ।
# save হলেই cache সাথে সাথে update হয়, তাই নতুন data দেখতে দেরি হয় না।
_CACHE = {}
_CACHE_LOCK = threading.Lock()
_CACHE_TTL = 10


def _cache_get(key):
    with _CACHE_LOCK:
        item = _CACHE.get(key)
        if item and time.time() - item[0] < _CACHE_TTL:
            return item[1]
    return None


def _cache_set(key, value):
    with _CACHE_LOCK:
        _CACHE[key] = (time.time(), value)


def access_token():
    return hashlib.sha256(("loki-cleaner:" + ACCESS_PASSWORD).encode()).hexdigest()


def hash_pw(password):
    return hashlib.sha256(("loki-user:" + password).encode()).hexdigest()


def load_users():
    cached = _cache_get("users")
    if cached is not None:
        return {name: dict(rec) for name, rec in cached.items()}
    users = _load_users_uncached()
    _cache_set("users", {name: dict(rec) for name, rec in users.items()})
    return users


def _load_users_uncached():
    try:
        data = _db_get("users")
        if data is None:
            with open(USERS_FILE, encoding="utf-8") as f:
                data = json.load(f)
        if isinstance(data, dict):
            users = {}
            for name, rec in data.items():
                if isinstance(rec, dict):
                    users[name] = {"pw": rec.get("pw", ""), "expires": int(rec.get("expires", 0) or 0), "limit": int(rec.get("limit", 0) or 0)}
                else:
                    users[name] = {"pw": rec, "expires": 0, "limit": 0}
            return users
    except Exception:
        pass
    # ফাইল না থাকলে Environment-এর APP_USERS থেকে বানাও: "name:pass,name2:pass2"
    users = {}
    for pair in os.environ.get("APP_USERS", "").split(","):
        name, _, pw = pair.strip().partition(":")
        if name and pw:
            users[name] = {"pw": hash_pw(pw), "expires": 0, "limit": 0}
    return users


def user_record(users, name):
    rec = users.get(name) or {}
    if isinstance(rec, dict):
        return rec.get("pw", ""), int(rec.get("expires", 0) or 0)
    return rec, 0


FILE_LOCK = threading.Lock()


def save_users(users):
    with FILE_LOCK:
        saved = False
        try:
            saved = bool(_db_set("users", users))
        except Exception:
            pass
        if not saved:
            try:
                with open(USERS_FILE, "w", encoding="utf-8") as f:
                    json.dump(users, f, ensure_ascii=False)
                saved = True
            except Exception:
                pass
        if saved:
            _cache_set("users", {name: (dict(rec) if isinstance(rec, dict) else {"pw": rec, "expires": 0, "limit": 0})
                                   for name, rec in users.items()})


USER_SESSION_SECONDS = 30 * 24 * 60 * 60
ADMIN_SESSION_SECONDS = 30 * 24 * 60 * 60


def user_token(username, pw_hash, expiry):
    return hashlib.sha256(f"loki-session:{username}:{pw_hash}:{expiry}".encode()).hexdigest()


def admin_token(expiry):
    return hashlib.sha256(f"loki-admin:{ADMIN_PASSWORD}:{expiry}".encode()).hexdigest()


def connect(email, app_password):
    mail = imaplib.IMAP4_SSL("imap.gmail.com", 993)
    try:
        # Small IMAP commands should not wait for Nagle coalescing.
        import socket as _socket
        mail.sock.setsockopt(_socket.IPPROTO_TCP, _socket.TCP_NODELAY, 1)
    except Exception:
        pass
    mail.login(email, app_password)
    return mail


def parse_folder_name(line):
    # LIST লাইন: (\\HasNoChildren) "/" "INBOX"  বা  (\\HasNoChildren) "/" "[Gmail]/Sent Mail"
    # শেষের কোট করা নামটাই ফোল্ডার
    m = re.search(r'"([^"]+)"\s*$', line)
    if m:
        return m.group(1)
    # কোট না থাকলে শেষ শব্দ
    parts = line.rsplit(" ", 1)
    return parts[-1].strip().strip('"')


def list_folders(mail):
    cached = getattr(mail, "_loki_folders", None)
    if cached is not None:
        return cached
    typ, data = mail.list()
    folders = []
    if typ != "OK":
        return folders
    for item in (data or []):
        try:
            decoded = item.decode() if isinstance(item, bytes) else str(item)
            name = parse_folder_name(decoded)
            if name:
                folders.append(name)
        except Exception:
            pass
    try:
        mail._loki_folders = folders
    except Exception:
        pass
    return folders


def find_folder(mail, keywords, default):
    for f in list_folders(mail):
        low = f.lower()
        if any(k in low for k in keywords):
            return f
    return default


def find_trash_folder(mail):
    return find_folder(mail, ["trash", "bin"], "[Gmail]/Trash")


def find_all_mail_folder(mail):
    return find_folder(mail, ["all mail"], "[Gmail]/All Mail")


def find_sent_folder(mail):
    return find_folder(mail, ["sent"], "[Gmail]/Sent Mail")


def find_spam_folder(mail):
    return find_folder(mail, ["spam"], "[Gmail]/Spam")


def find_chats_folder(mail):
    return find_folder(mail, ["chat"], "[Gmail]/Chats")


def count_in_folder(mail, folder):
    try:
        typ, data = mail.select(folder, readonly=True)
        if typ != "OK":
            return 0
        try:
            return int(data[0])
        except Exception:
            pass
        typ2, data = mail.search(None, "ALL")
        if typ2 != "OK":
            return 0
        ids = data[0].split() if data and data[0] else []
        return len(ids)
    except Exception:
        return 0


def get_counts(email, app_password):
    mail = connect(email, app_password)
    try:
        trash = find_trash_folder(mail)
        all_mail = find_all_mail_folder(mail)
        sent = find_sent_folder(mail)
        spam = find_spam_folder(mail)
        chats = find_chats_folder(mail)
        return {
            "inbox": count_in_folder(mail, "INBOX"),
            "sent": count_in_folder(mail, sent),
            "spam": count_in_folder(mail, spam),
            "chats": count_in_folder(mail, chats),
            "trash": count_in_folder(mail, trash),
            "all_mail": count_in_folder(mail, all_mail),
        }
    finally:
        try:
            mail.logout()
        except Exception:
            pass


def _folder_count(mail, folder):
    """SELECT a folder and return its message count, or None on failure."""
    try:
        typ, data = mail.select(folder)
        if typ != "OK":
            return None
        return int(data[0])
    except Exception:
        return None


def _store_all(mail, permanent):
    """Flag/move EVERY message in the selected folder with one command.

    Uses the UID set 1:* instead of searching and listing every UID, and
    .SILENT so Gmail does not send one untagged reply per message (that
    per-message flood is the main reason big deletes crawl). Falls back
    to the plain form if .SILENT is rejected. Returns (ok, used_deleted).
    """
    if permanent:
        attempts = [("+FLAGS.SILENT", "\\Deleted"), ("+FLAGS", "\\Deleted")]
    else:
        attempts = [("+X-GM-LABELS.SILENT", "(\\Trash)"),
                    ("+X-GM-LABELS", "(\\Trash)"),
                    ("+FLAGS.SILENT", "\\Deleted"),
                    ("+FLAGS", "\\Deleted")]
    for item, value in attempts:
        try:
            typ, _ = mail.uid("STORE", "1:*", item, value)
        except Exception:
            return False, False
        if typ == "OK":
            return True, value == "\\Deleted"
    return False, False


def _delete_batched(mail, permanent):
    """Old-style fallback: UID SEARCH + batches. Returns count flagged."""
    try:
        typ2, data = mail.uid("SEARCH", None, "ALL")
        if typ2 != "OK":
            return 0
    except Exception:
        return 0
    ids = data[0].split() if data and data[0] else []
    done = 0
    for i in range(0, len(ids), 2000):
        batch = b",".join(ids[i:i + 2000])
        try:
            if permanent:
                typ3, _ = mail.uid("STORE", batch, "+FLAGS.SILENT", "\\Deleted")
                if typ3 != "OK":
                    typ3, _ = mail.uid("STORE", batch, "+FLAGS", "\\Deleted")
            else:
                typ3, _ = mail.uid("STORE", batch, "+X-GM-LABELS.SILENT", "(\\Trash)")
                if typ3 != "OK":
                    typ3, _ = mail.uid("STORE", batch, "+X-GM-LABELS", "(\\Trash)")
                if typ3 != "OK":
                    typ3, _ = mail.uid("STORE", batch, "+FLAGS.SILENT", "\\Deleted")
                if typ3 != "OK":
                    typ3, _ = mail.uid("STORE", batch, "+FLAGS", "\\Deleted")
            if typ3 == "OK":
                done += len(ids[i:i + 2000])
        except Exception:
            pass
    return done


def delete_all_in_folder(mail, folder, permanent=False):
    # Normal folders: move mails to Trash. Trash folder: delete forever.
    # Fast path: one UID STORE 1:* for the whole folder, count taken from
    # SELECT before/after (exact, no SEARCH listing every UID). Repeat
    # only while the folder still has mail and progress is being made.
    total = 0
    for _round in range(20):
        before = _folder_count(mail, folder)
        if not before:
            break
        ok, used_deleted = _store_all(mail, permanent)
        if not ok:
            # Whole-folder command refused: fall back to batched deletes.
            done = _delete_batched(mail, permanent)
            used_deleted = True
            if done == 0:
                break
        if used_deleted:
            # CLOSE expunges \Deleted silently; EXPUNGE would make Gmail
            # send one untagged reply per deleted message.
            try:
                mail.close()
            except Exception:
                try:
                    mail.expunge()
                except Exception:
                    pass
        after = _folder_count(mail, folder)
        if after is None:
            # Cannot verify; trust the successful STORE for this round.
            total += before
            break
        if after >= before and ok:
            # STORE said OK but the count has not dropped yet (Gmail can
            # lag): close/reopen once and recount before deciding.
            try:
                mail.close()
            except Exception:
                pass
            recount = _folder_count(mail, folder)
            if recount is not None:
                after = recount
            if after >= before:
                # Moved to Trash per Gmail's OK reply; count it once.
                total += before
                break
        total += max(0, before - after)
        if after == 0 or after >= before:
            break
    return total

def clean_all(email, app_password, targets=None, include_all_mail=False):
    if targets is None:
        targets = {"inbox", "spam", "chats", "sent"}
    mail = connect(email, app_password)
    try:
        trash = find_trash_folder(mail)
        sent = find_sent_folder(mail)
        spam = find_spam_folder(mail)
        chats = find_chats_folder(mail)
        result = {"inbox_deleted": 0, "sent_deleted": 0, "spam_deleted": 0,
                  "chats_deleted": 0, "trash_deleted": 0, "all_mail_deleted": 0}
        cleaned = set()
        if "inbox" in targets:
            result["inbox_deleted"] = delete_all_in_folder(mail, "INBOX")
            cleaned.add("INBOX")
        if "sent" in targets:
            result["sent_deleted"] = delete_all_in_folder(mail, sent)
            cleaned.add(sent)
        if "spam" in targets:
            result["spam_deleted"] = delete_all_in_folder(mail, spam)
            cleaned.add(spam)
        if "chats" in targets:
            result["chats_deleted"] = delete_all_in_folder(mail, chats)
            cleaned.add(chats)
        # Important / Purchases / Outbox: no box, always cleared automatically.
        # Skip folders already cleaned above (spam was done twice before),
        # and when All Mail will be cleared anyway, label folders whose
        # mail also lives in All Mail need no separate pass.
        for kw in ("starred", "snoozed", "important", "purchases", "scheduled", "outbox", "drafts", "spam"):
            if include_all_mail and kw in ("starred", "snoozed", "important", "purchases"):
                continue
            folder = find_folder(mail, [kw], "")
            if folder and folder not in cleaned:
                cleaned.add(folder)
                delete_all_in_folder(mail, folder)
        if include_all_mail:
            all_folder = find_all_mail_folder(mail)
            result["all_mail_deleted"] = delete_all_in_folder(mail, all_folder)
        # One permanent Trash pass at the very end: everything moved above
        # is in Trash by now, so the total count is the same as before
        # (previously Trash was emptied twice when All Mail was included).
        result["trash_deleted"] = delete_all_in_folder(mail, trash, permanent=True)
        return result
    finally:
        try:
            mail.logout()
        except Exception:
            pass


# ---------- ডিজাইন (স্পেসের ডিজাইনের হুবহু) ----------

BN_DIGITS = str.maketrans("0123456789", "0123456789")


def bn_num(n):
    return f"{n:,}".translate(BN_DIGITS)


def icon(paths, size=24, cls=""):
    return (f'<svg class="{cls}" width="{size}" height="{size}" viewBox="0 0 24 24" fill="none" '
            f'stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" '
            f'aria-hidden="true">{paths}</svg>')


ICON_TRASH = '<path d="M3 6h18"/><path d="M19 6v14a2 2 0 0 1-2 2H7a2 2 0 0 1-2-2V6"/><path d="M8 6V4a2 2 0 0 1 2-2h4a2 2 0 0 1 2 2v2"/><line x1="10" x2="10" y1="11" y2="17"/><line x1="14" x2="14" y1="11" y2="17"/>'
ICON_INBOX = '<polyline points="22 12 16 12 14 15 10 15 8 12 2 12"/><path d="M5.45 5.11 2 12v6a2 2 0 0 0 2 2h16a2 2 0 0 0 2-2v-6l-3.45-6.89A2 2 0 0 0 16.76 4H7.24a2 2 0 0 0-1.79 1.11z"/>'
ICON_SEND = '<path d="m22 2-7 20-4-9-9-4Z"/><path d="M22 2 11 13"/>'
ICON_SHIELD_ALERT = '<path d="M20 13c0 5-3.5 7.5-7.66 8.95a1 1 0 0 1-.67-.01C7.5 20.5 4 18 4 13V6a1 1 0 0 1 1-1c2 0 4.5-1.2 6.24-2.72a1.17 1.17 0 0 1 1.52 0C14.51 3.81 17 5 19 5a1 1 0 0 1 1 1z"/><path d="M12 8v4"/><path d="M12 16h.01"/>'
ICON_CHATS = '<path d="M14 9a2 2 0 0 1-2 2H6l-4 4V4a2 2 0 0 1 2-2h8a2 2 0 0 1 2 2z"/><path d="M18 9h2a2 2 0 0 1 2 2v11l-4-4h-6a2 2 0 0 1-2-2v-1"/>'
ICON_MAIL = '<rect width="20" height="16" x="2" y="4" rx="2"/><path d="m22 7-8.97 5.7a1.94 1.94 0 0 1-2.06 0L2 7"/>'
ICON_KEY = '<path d="M2 18v3c0 .6.4 1 1 1h4v-3h3v-3h2l1.4-1.4a6.5 6.5 0 1 0-4-4Z"/><circle cx="16.5" cy="7.5" r=".5"/>'
ICON_EYE = '<path d="M2.062 12.348a1 1 0 0 1 0-.696 10.75 10.75 0 0 1 19.876 0 1 1 0 0 1 0 .696 10.75 10.75 0 0 1-19.876 0"/><circle cx="12" cy="12" r="3"/>'
ICON_LIST = '<path d="M3 17l2 2 4-4"/><path d="M3 7l2 2 4-4"/><path d="M13 6h8"/><path d="M13 12h8"/><path d="M13 18h8"/>'
ICON_ALERT = '<path d="m21.73 18-8-14a2 2 0 0 0-3.48 0l-8 14A2 2 0 0 0 4 21h16a2 2 0 0 0 1.73-3"/><path d="M12 9v4"/><path d="M12 17h.01"/>'
ICON_LOCK = '<rect width="18" height="11" x="3" y="11" rx="2" ry="2"/><path d="M7 11V7a5 5 0 0 1 10 0v4"/>'
ICON_SHIELD_CHECK = '<path d="M20 13c0 5-3.5 7.5-7.66 8.95a1 1 0 0 1-.67-.01C7.5 20.5 4 18 4 13V6a1 1 0 0 1 1-1c2 0 4.5-1.2 6.24-2.72a1.17 1.17 0 0 1 1.52 0C14.51 3.81 17 5 19 5a1 1 0 0 1 1 1z"/><path d="m9 12 2 2 4-4"/>'
ICON_CHECK_CIRCLE = '<circle cx="12" cy="12" r="10"/><path d="m9 12 2 2 4-4"/>'
ICON_CHEVRON = '<path d="m6 9 6 6 6-6"/>'

FOLDERS = [
    ("inbox", "Inbox", "All received mails", ICON_INBOX),
    ("sent", "Sent", "All sent mails", ICON_SEND),
    ("spam", "Spam", "All mails in Spam", ICON_SHIELD_ALERT),
]

CSS = """
*{box-sizing:border-box;margin:0;padding:0}
:root{
--bg:#020617;--bg-grad:linear-gradient(rgba(0,255,255,.14) 1px,transparent 1px),linear-gradient(90deg,rgba(0,255,255,.14) 1px,transparent 1px),radial-gradient(900px 560px at 50% -6%,rgba(0,229,255,.35),transparent 65%),radial-gradient(820px 540px at 92% 108%,rgba(0,120,255,.28),transparent 60%),#020617;--card:rgba(255,255,255,.08);--input:rgba(255,255,255,.88);--text:#ffffff;--muted:rgba(255,255,255,.95);--border:rgba(255,255,255,.35);--red:#ff5e62;--red-dark:#ffd9d9;--pink:rgba(255,94,98,.28);--hero:rgba(255,255,255,.08);--chip:rgba(255,255,255,.16);--hero-text:#ffffff;--hero-muted:rgba(255,255,255,.95);--warn-bg:rgba(254,243,199,.94);--warn-border:#f59e0b;--warn-text:#92400e;--green:#7bf1a8;--green-bg:rgba(37,211,102,.22);--shadow:0 12px 32px rgba(0,0,0,.25)}
@media (prefers-color-scheme:dark){:root{--bg:#020617;--bg-grad:linear-gradient(rgba(0,255,255,.14) 1px,transparent 1px),linear-gradient(90deg,rgba(0,255,255,.14) 1px,transparent 1px),radial-gradient(900px 560px at 50% -6%,rgba(0,229,255,.35),transparent 65%),radial-gradient(820px 540px at 92% 108%,rgba(0,120,255,.28),transparent 60%),#020617;--card:rgba(255,255,255,.08);--input:rgba(255,255,255,.88);--text:#ffffff;--muted:rgba(255,255,255,.95);--border:rgba(255,255,255,.35);--red:#ff5e62;--red-dark:#ffd9d9;--pink:rgba(255,94,98,.28);--hero:rgba(255,255,255,.08);--chip:rgba(255,255,255,.16);--hero-text:#ffffff;--hero-muted:rgba(255,255,255,.95);--warn-bg:rgba(254,243,199,.94);--warn-border:#f59e0b;--warn-text:#92400e;--green:#7bf1a8;--green-bg:rgba(37,211,102,.22);--shadow:0 12px 32px rgba(0,0,0,.25)}}
body{font-family:'Hind Siliguri',system-ui,-apple-system,'Segoe UI',sans-serif;background:var(--bg-grad);background-attachment:fixed;min-height:100vh;color:var(--text);line-height:1.6}
.wrap{max-width:672px;margin:0 auto;padding:16px 16px 64px;zoom:.8}
@media(min-width:640px){.wrap{padding:16px 24px 64px}}
.hero{background:var(--hero);border-radius:24px;overflow:hidden;box-shadow:var(--shadow);margin-bottom:28px}
.hero-strip{height:6px;background:#d93025}
.hero-in{padding:20px}
@media(min-width:640px){.hero-in{padding:28px}}
.hero-top{display:flex;gap:16px;align-items:flex-start}
.hero-icon{width:56px;height:56px;flex:none;background:#d93025;border-radius:16px;display:flex;align-items:center;justify-content:center;color:#fff}
.hero h1{color:var(--hero-text);font-size:24px;font-weight:700;line-height:1.25}
@media(min-width:640px){.hero h1{font-size:30px}}
.hero-sub{color:var(--hero-muted);margin-top:4px;font-size:15px}
.chips{display:flex;flex-wrap:wrap;gap:8px;margin-top:18px}
.chip{display:inline-flex;align-items:center;gap:6px;background:var(--chip);color:#fff;border-radius:999px;padding:5px 14px;font-size:14px;font-weight:500}
.chip svg{color:#ff6b61}
.hero-note{border-top:1px solid rgba(255,255,255,.1);margin-top:18px;padding-top:14px;display:flex;gap:10px;color:var(--hero-muted);font-size:14px}
.hero-note svg{color:#34d399;flex:none;margin-top:2px}
.step-head{display:flex;gap:12px;align-items:flex-start;margin:28px 0 14px}
.step-num{width:32px;height:32px;flex:none;background:var(--text);color:var(--bg);border-radius:50%;display:flex;align-items:center;justify-content:center;font-weight:700;font-size:16px}
.step-head h2{font-size:18px;font-weight:700;line-height:1.35}
.step-head p{color:var(--muted);font-size:14px}
.card{background:var(--card);border:1px solid var(--border);border-radius:16px;box-shadow:var(--shadow);padding:20px}
.field{margin-bottom:16px}
.field:last-child{margin-bottom:0}
.field label{display:block;font-weight:700;font-size:18px;margin-bottom:8px}
.input-box{display:flex;align-items:center;gap:8px;background:var(--input);border:1px solid var(--border);border-radius:12px;padding:0 12px}
.input-box svg{color:var(--muted);flex:none}
.input-box input{flex:1;border:0;background:transparent;padding:12px 0;font-size:16px;color:var(--text);outline:none;font-family:inherit;min-width:0}
.input-box:focus-within{border-color:var(--red);background:var(--card);box-shadow:0 0 0 3px var(--pink)}
.eye-btn{background:none;border:0;cursor:pointer;color:var(--muted);display:flex;padding:4px}
.field-note{color:var(--muted);font-size:13px;margin-top:6px}
.error-box{background:var(--pink);color:var(--red-dark);border-radius:12px;padding:12px 14px;margin-top:16px;font-size:14px;font-weight:500}
@media (prefers-color-scheme:dark){.error-box{color:#f28b82}}
.grid{display:grid;grid-template-columns:1fr;gap:8px}
.folder-card{position:relative;background:var(--card);border:1px solid var(--border);border-radius:12px;box-shadow:var(--shadow);padding:16px 18px;cursor:pointer;display:block;width:100%}
.folder-card .f-icon{color:var(--muted)}
.folder-card .f-name{font-size:24px;font-weight:800}
.folder-card .f-desc{color:var(--muted);font-size:11px}
.folder-card.selected{background:color-mix(in srgb,var(--pink) 55%,var(--card));border-color:var(--red);box-shadow:0 0 0 1px var(--red)}
.folder-card.selected .f-icon{color:var(--red)}
.folder-card input[type=checkbox]{position:absolute;top:12px;right:12px;width:24px;height:24px;appearance:none;-webkit-appearance:none;border:2px solid var(--border);border-radius:6px;background:var(--card);cursor:pointer}
.folder-card input[type=checkbox]:checked{background:var(--red) url("data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 24 24' fill='none' stroke='white' stroke-width='3.5' stroke-linecap='round' stroke-linejoin='round'%3E%3Cpath d='M20 6 9 17l-5-5'/%3E%3C/svg%3E") center/16px no-repeat;border-color:var(--red)}
.count-badge{display:inline-block;margin-left:10px;background:transparent;color:var(--text);font-size:24px;font-weight:800}
.dashed-card{display:flex;gap:14px;align-items:center;background:var(--card);border:1.5px dashed var(--red);border-radius:16px;padding:16px;margin-top:12px;cursor:pointer}
.dashed-icon{width:44px;height:44px;flex:none;background:var(--pink);border-radius:12px;display:flex;align-items:center;justify-content:center;color:var(--red)}
.dashed-card .d-name{font-weight:700;display:flex;align-items:center;gap:6px}
.dashed-card .d-name svg{color:var(--muted)}
.dashed-card .d-desc{color:var(--muted);font-size:13px}
.dashed-card .count-badge{margin-top:0;margin-left:auto;flex:none}
.dashed-card input[type=checkbox]{width:24px;height:24px;flex:none;appearance:none;-webkit-appearance:none;border:2px solid var(--border);border-radius:6px;background:var(--card);cursor:pointer}
.dashed-card input[type=checkbox]:checked{background:var(--red) url("data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 24 24' fill='none' stroke='white' stroke-width='3.5' stroke-linecap='round' stroke-linejoin='round'%3E%3Cpath d='M20 6 9 17l-5-5'/%3E%3C/svg%3E") center/16px no-repeat;border-color:var(--red)}
.count-btn{width:100%;margin-top:14px;background:linear-gradient(90deg,rgba(0,229,255,.22),rgba(0,120,255,.22));border-radius:14px;padding:16px;font-size:19px;font-weight:800;letter-spacing:.2px;color:var(--text);cursor:pointer;display:flex;align-items:center;justify-content:center;gap:8px;font-family:inherit;box-shadow:var(--shadow)}
.count-btn:hover{border-color:var(--muted)}
.count-total{text-align:center;color:var(--muted);font-size:14px;margin-top:10px}
.warn{background:var(--warn-bg);border:1px solid var(--warn-border);color:var(--warn-text);border-radius:16px;padding:16px;display:flex;gap:12px;font-size:15px}
.warn svg{flex:none;margin-top:2px}
.understand{display:flex;gap:12px;align-items:flex-start;background:var(--card);border:1px solid var(--border);border-radius:16px;box-shadow:var(--shadow);padding:16px;margin-top:12px;cursor:pointer;font-size:15px}
.understand.checked{border-color:var(--red);box-shadow:0 0 0 1px var(--red)}
.understand input[type=checkbox]{width:20px;height:20px;flex:none;margin-top:3px;appearance:none;-webkit-appearance:none;border:2px solid var(--border);border-radius:5px;background:var(--card);cursor:pointer}
.understand input[type=checkbox]:checked{background:var(--red) url("data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 24 24' fill='none' stroke='white' stroke-width='3.5' stroke-linecap='round' stroke-linejoin='round'%3E%3Cpath d='M20 6 9 17l-5-5'/%3E%3C/svg%3E") center/14px no-repeat;border-color:var(--red)}
.delete-btn{width:100%;margin-top:14px;background:#d93025;color:#fff;border:0;border-radius:16px;padding:16px;font-size:18px;font-weight:700;cursor:pointer;display:flex;align-items:center;justify-content:center;gap:10px;font-family:inherit}
.delete-btn:hover:not(:disabled){background:#b3261e}
.delete-btn:disabled{opacity:.4;cursor:not-allowed}
@media (prefers-color-scheme:dark){.delete-btn{background:#f28b82;color:#3c0d0a}.delete-btn:hover:not(:disabled){background:#f28b82}}
.delete-note{text-align:center;color:var(--muted);font-size:13px;margin-top:10px;display:none}
.help{margin-top:36px}
.help h2{font-size:18px;font-weight:700;margin-bottom:12px}
.help details{background:var(--card);border:1px solid var(--border);border-radius:16px;box-shadow:var(--shadow);margin-bottom:10px}
.help summary{list-style:none;cursor:pointer;padding:16px;font-weight:600;display:flex;justify-content:space-between;align-items:center;gap:12px}
.help summary::-webkit-details-marker{display:none}
.help summary svg{color:var(--muted);flex:none;transition:transform .2s}
.help details[open] summary svg{transform:rotate(180deg)}
.help .help-body{padding:0 16px 16px;color:var(--muted);font-size:14px}
.help .help-body ol,.help .help-body ul{margin-left:20px}
.footer-box{background:rgba(255,255,255,.08);border:3.5px solid #ffffff;border-radius:14px;padding:12px 20px;margin:36px auto 0;text-align:center;width:fit-content;max-width:100%}
.footer{text-align:center;color:var(--muted);font-size:15px;font-weight:800}
.wa-contact{text-align:center;margin-top:10px;font-size:13px;font-weight:700}.wa-contact a{display:inline-flex;align-items:center;gap:7px;color:var(--muted);text-decoration:none}.wa-contact a:hover{color:#1da851}.wa-contact svg{width:18px;height:18px;flex:none}
.dialog-back{position:fixed;inset:0;background:rgba(0,0,0,.5);backdrop-filter:blur(3px);display:none;align-items:flex-end;justify-content:center;z-index:50}
@media(min-width:640px){.dialog-back{align-items:center}}
.dialog-back.open{display:flex}
.dialog{background:var(--card);border-radius:24px;max-width:448px;width:calc(100% - 32px);margin:16px;padding:24px;box-shadow:0 20px 50px rgba(0,0,0,.3)}
.dialog-icon{width:48px;height:48px;background:var(--pink);border-radius:12px;display:flex;align-items:center;justify-content:center;color:var(--red);margin-bottom:14px}
.dialog h3{font-size:19px;font-weight:700;margin-bottom:6px}
.dialog p{color:var(--muted);font-size:14px}
.dialog-list{border:1px solid var(--border);border-radius:12px;margin:16px 0;overflow:hidden}
.dialog-list div{display:flex;align-items:center;gap:10px;padding:10px 14px;font-weight:600;font-size:14px;border-bottom:1px solid var(--border)}
.dialog-list div:last-child{border-bottom:0}
.dialog-list svg{color:var(--red)}
.dialog-list .n{margin-left:auto;color:var(--muted);font-weight:500}
.dialog-btns{display:flex;gap:8px}
.dialog-btns button{flex:1;padding:13px;border-radius:12px;font-size:15px;font-weight:700;cursor:pointer;font-family:inherit;display:flex;align-items:center;justify-content:center;gap:8px}
.btn-back{background:var(--card);border:1px solid var(--border);color:var(--text)}
.btn-yes{background:#d93025;border:0;color:#fff}
@media (prefers-color-scheme:dark){.btn-yes{background:#f28b82;color:#3c0d0a}}
.success-head{display:flex;gap:12px;align-items:center;font-weight:700;font-size:17px}
.success-head svg{color:var(--green);flex:none}
.result-list{margin-top:16px;border-top:1px solid var(--border)}
.result-list div{display:flex;align-items:center;gap:10px;flex-wrap:wrap;padding:11px 2px;border-bottom:1px solid var(--border);font-weight:600;font-size:14px}
.result-list svg{color:var(--red)}
.result-list .n{margin-left:auto;color:var(--muted);font-weight:500}
.again-btn{display:block;text-align:center;width:100%;margin-top:18px;background:var(--card);border:3.5px solid #ffffff;border-radius:14px;padding:13px;font-weight:600;color:var(--text);text-decoration:none}
.spin{animation:rot 1s linear infinite}
@keyframes rot{to{transform:rotate(360deg)}}
.card,.folder-card,.dashed-card,.understand,.help details,.count-btn,.again-btn,.hero{backdrop-filter:blur(14px);-webkit-backdrop-filter:blur(14px)}
.hero{border:1px solid rgba(255,255,255,.28)}
.input-box input{color:#16181d}
.input-box select{flex:1;border:0;background:transparent;padding:12px 24px 12px 0;font-size:16px;color:#16181d;outline:none;font-family:inherit;min-width:0;appearance:none;-webkit-appearance:none;cursor:pointer;background-image:url("data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' width='14' height='14' viewBox='0 0 24 24' fill='none' stroke='%2316181d' stroke-width='2.5' stroke-linecap='round' stroke-linejoin='round'%3E%3Cpath d='m6 9 6 6 6-6'/%3E%3C/svg%3E");background-repeat:no-repeat;background-position:right center}
.input-box select option{color:#16181d;background:#ffffff;font-size:16px}
.day-dd{position:relative;z-index:100}
.card:focus-within{position:relative;z-index:100}
.day-btn{width:100%;cursor:pointer;font-family:inherit;text-align:left}
.day-btn #dayLabel{flex:1;padding:12px 0;font-size:16px;font-weight:600;color:#16181d}
.day-arrow{color:#16181d;font-size:14px}
.day-panel{position:absolute;left:0;right:0;top:calc(100% + 8px);z-index:50;background:rgba(24,20,40,.97);border:3.5px solid #ffffff;border-radius:16px;padding:8px;box-shadow:0 18px 40px rgba(0,0,0,.55);max-height:264px;overflow:auto}
.day-opt{padding:11px 14px;border-radius:10px;font-size:16px;color:#ffffff;cursor:pointer}
.day-opt:hover{background:rgba(255,255,255,.12)}
.day-opt.sel{background:linear-gradient(90deg,#ff5e62,#ff8a5c);font-weight:700}
.input-box svg,.eye-btn{color:#5b6068}
.input-box:focus-within{background:#ffffff}
.step-num{background:#ffffff;color:#2b1055}
.folder-card.selected{background:rgba(255,94,98,.32)}
.count-badge{background:transparent;color:#ffffff}
.dashed-icon,.dialog-icon{background:rgba(255,94,98,.32);color:#ffb3b5}
.dialog{background:rgba(30,24,48,.94);backdrop-filter:blur(16px);border:1px solid rgba(255,255,255,.25);color:#ffffff}
.btn-back{background:rgba(255,255,255,.14)}
.btn-yes,.delete-btn{background:#d93025;color:#ffffff}
.delete-btn:hover:not(:disabled){background:#b3261e}
.error-box{color:#ffe1e1}
.footer,.wa-contact a{color:#ffffff;text-shadow:0 1px 6px rgba(0,0,0,.35)}
.wa-contact a:hover{color:#7bf1a8}
.card,.folder-card,.understand,.help details,.count-btn,.hero{border:3.5px solid #ffffff}
.folder-card.selected{border-color:#ff5e62}
.wrap{text-shadow:0 1px 8px rgba(0,0,0,.45)}
.input-box input,.warn{text-shadow:none}
.step-head p,.field-note,.folder-card .f-desc,.dashed-card .d-desc,.help .help-body,.hero-sub,.count-total{font-weight:600}
body{background-size:26px 26px,26px 26px,auto,auto,auto;background-position:0 0,0 0,0 0,0 0,0 0}




"""

JS = """
<script>
document.querySelectorAll('.folder-card input[type=checkbox]').forEach(function(cb){
  cb.addEventListener('change',function(){cb.closest('.folder-card').classList.toggle('selected',cb.checked);});
});
var und=document.getElementById('understand'),delBtn=document.getElementById('deleteBtn');
if(und&&delBtn){und.addEventListener('change',function(){
  delBtn.disabled=!und.checked;
  und.closest('.understand').classList.toggle('checked',und.checked);
});}
var eye=document.getElementById('eyeBtn'),pw=document.getElementById('appPassword');
if(eye&&pw){eye.addEventListener('click',function(){pw.type=(pw.type==='password')?'text':'password';});}
function fieldsOk(){
  var em=document.getElementById('email'),ap=document.getElementById('appPassword');
  if(!em||!em.value.trim()){if(em){em.focus();em.reportValidity();}return false;}
  if(!ap||!ap.value.trim()){if(ap){ap.focus();ap.reportValidity();}return false;}
  return true;
}
if(delBtn){delBtn.addEventListener('click',function(e){
  if(!fieldsOk()){e.preventDefault();return;}
  delBtn.innerHTML='Deleting…';
  var n=document.getElementById('deleteNote');if(n)n.style.display='block';
});}
var countBtn=document.getElementById('countBtn');
if(countBtn){countBtn.addEventListener('click',function(e){
  if(!fieldsOk()){e.preventDefault();return;}
  countBtn.innerHTML='Counting…';countBtn.disabled=true;
  document.getElementById('mainForm').requestSubmit(countBtn);
});}
</script>
"""


def hero_html(admin_link=False):
    chips = "".join(
        f'<span class="chip">{icon(ic, 16)}{name}</span>'
        for _, name, _, ic in FOLDERS
    ) + f'<span class="chip">{icon(ICON_MAIL, 16)}All Mail</span><span class="chip">{icon(ICON_TRASH, 16)}Trash</span>'
    title = '<a href="/admin" style="color:inherit;text-decoration:none">LOKI</a> - Gmail Cleaner' if admin_link else 'LOKI - Gmail Cleaner'
    return f"""
<div class="hero"><div class="hero-strip"></div><div class="hero-in">
<div class="hero-top">
<div class="hero-icon">{icon(ICON_TRASH, 28)}</div>
<div>
<h1>{title}</h1>
<p class="hero-sub">Clean all mails from your Gmail in one click — permanently, including Trash.</p>
</div>
</div>
<div class="chips">{chips}</div>
</div></div>
"""


def step_head(num_bn, title, hint=""):
    hint_html = f"<p>{hint}</p>" if hint else ""
    return f'<div class="step-head"><div class="step-num">{num_bn}</div><div><h2>{title}</h2>{hint_html}</div></div>'


def help_html():
    return f"""
<div class="help">
<h2>Help and guide</h2>
<details><summary>How to create an App Password?{icon(ICON_CHEVRON, 20)}</summary>
<div class="help-body"><ol>
<li>Turn on 2-Step Verification on your Google account.</li>
<li>Go to Google Account &gt; Security &gt; App passwords.</li>
<li>Choose Mail, create the 16-character code, then paste it above.</li>
</ol></div></details>
<details><summary>Fix Gmail IMAP settings{icon(ICON_CHEVRON, 20)}</summary>
<div class="help-body"><ul>
<li>Gmail Settings &gt; See all settings &gt; Forwarding and POP/IMAP &gt; Enable IMAP.</li>
<li>Keep Auto-Expunge off.</li>
<li>Choose “Move the message to the Trash” and Save Changes.</li>
</ul></div></details>
</div>
<div class="footer-box"><div class="footer">Made by LOKI for Gmail Cleaner</div>
<div class="wa-contact"><a href="https://wa.me/8801341572367" target="_blank" rel="noopener" aria-label="WhatsApp"><svg viewBox="0 0 24 24" aria-hidden="true"><circle cx="12" cy="12" r="12" fill="#25D366"/><path fill="#fff" transform="translate(4.2 4.2) scale(0.65)" d="M6.62 10.79c1.44 2.83 3.76 5.14 6.59 6.59l2.2-2.2c.27-.27.67-.36 1.02-.24 1.12.37 2.33.57 3.57.57.55 0 1 .45 1 1V20c0 .55-.45 1-1 1-9.39 0-17-7.61-17-17 0-.55.45-1 1-1h3.5c.55 0 1 .45 1 1 0 1.25.2 2.45.57 3.57.11.35.03.74-.25 1.02l-2.2 2.2z"/></svg><span>Admin contact: +8801341-572367</span></a></div><div class="wa-contact"><a href="https://wa.me/8801408814659" target="_blank" rel="noopener" aria-label="WhatsApp"><svg viewBox="0 0 24 24" aria-hidden="true"><circle cx="12" cy="12" r="12" fill="#25D366"/><path fill="#fff" transform="translate(4.2 4.2) scale(0.65)" d="M6.62 10.79c1.44 2.83 3.76 5.14 6.59 6.59l2.2-2.2c.27-.27.67-.36 1.02-.24 1.12.37 2.33.57 3.57.57.55 0 1 .45 1 1V20c0 .55-.45 1-1 1-9.39 0-17-7.61-17-17 0-.55.45-1 1-1h3.5c.55 0 1 .45 1 1 0 1.25.2 2.45.57 3.57.11.35.03.74-.25 1.02l-2.2 2.2z"/></svg><span>Admin contact: +8801408-814659</span></a></div></div>
"""


def render_page(email="", app_password="", targets=None, include_all=True,
                counts=None, error="", result=None, username=""):
    if targets is None:
        targets = {"inbox", "sent", "spam", "chats"}
    body = ['<!DOCTYPE html><html lang="bn"><head><meta charset="utf-8">',
            '<meta name="viewport" content="width=device-width, initial-scale=1">',
            '<title>LOKI - Gmail Cleaner</title>',
            '<link rel="icon" type="image/png" href="data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAIAAAACACAYAAADDPmHLAABWkklEQVR42u29d5hkZ3Un/HvfGypXd1VXV+c83ZOTJmkUkBgkIQQYzGeRBPjD7OLIYguEbPB+rHbXEsmw8tqsl2e9NhoBAj02RkYIIzAKII00SjOaPNMz0zlVVVcON73fH1Xn7VvV1SOJDOY+z2h6WtXVde857wm/8zvnAL++/l1f7N/bDX/yd0TIb0Jv9v+MckZ86P7W1K8V4JdcwLpdbhO2OmwJYxvjaqtw7K2c81bHscEYhgEeFBAND4JBQNgQ4jTALACmwtgztrBLGvc8I5gzLUqluV81BfmlV4C73yvaTaO8zYG4nDN2GcAuA0Qb52qIMxWMAUKsiNsRFiDEmu/HuSofC2fVvx3HhukYFQakBcQxBeohh4nnVC6e+5MveicAJn6tAD+zS7DPvsfYJIS43hHi1QD2c660q1yDEAK2sCCEAyGcldsTvHbGm91y478d129yAAgAAoxxMDBwroEzBkc4sG0jJ4CjYPiuwpWHlbD2zAf/J6v8WgF+Ctcn3l3eqDP+ekc4bxZC7NZVr0cIAdsx4QiHJAaAV/9mDsANCG5AKAU4PAeAw1LnIZQyIKqWAahZCCEAKNDMnqqyOB6oThQQChThrykRACYgYEulULgGzjhMqywAdkIw8ZCwxT9/5Mu+J34ZLMMvtAJ8+l1zAcZjrxGO9T7G8BpN8QYc4cB2TAghwJkCBgVCOHBYGULPwNETsPV5CM8iLCUNwQsQ3ICDChzHAeBAoCpwx3Fqf9sur8AhHAEIBcz2Ao4GbkWg2R3QrW5oTic0Jw5FBMDAIeDUFAJQuAqFq1VlYPwJCHYPF9q/3PolNvdrBXgF12dvyXfZXPtdJthbFc43MsZhOQaEEFC4Cs5UmHYZ6dJ55Jxz4KE5BNrz8IQr4KpVVRCn6uqFYBACcGwHYIBwqoKvKkPN6Ne+XrEEAo4QEI4NRwg40q0IwFGhOhFodg981hC8zhA8Tg8U+KUyMACKooMxDss25iDENx1u/vVH7gkd/bUCvBzBA+/XFL3LdqrCZIxD5R5YTgWJ/BmcT/wbzie+i5w9jlg8jKHhIfT09CHgC0JVNViWJQVbf9JXBG3bNhhjUhkYYy4FWPlZ989Xg0gHjNVcj2ODCQ2a3YGAvRlBZxu8Tj8U+CBgQcABZypURYNpVYoMuM/m5t2/SIrwC6EA//v9wp8tlm5lTPkDTdG7LNuEIyxwpoFzFcXKIsaXvofjc/+IydQhGHYeqqIhEAijq7MLg4OD6Onpgd/vh6ZpUnC2bdeddrcwOecwTbPOAtDXbmWg9wEgFabxvRxhVt2AUKHbPWix9yDs7IImYtXXwgJjHJrikYpgMueOPz3on/x3rwCfemfxnYqi3a5wdVs1oLOgcA0MHEv5Uzg5/w28OPNVLBcugnEOhetQFRWO48Dn86GjowPDw8Po7OxEMBgE5xyqqkIIIQVs27YUeuPJb3QHMgNosARuwTPGYFlWg9VwIIQN27HgCBuKCCFkX4ZW50r4nCEwqBAwpSJYtjnnCOvzYb/vs7/7BVb8d6cAn3t3eaMD9mnG+OsZGCzHAGcqOFOwkDuGZyf/D07OP4CSkYbCNUBwcM7rhBAIBNDR0YHBwUF0dHSgtbUVjuNAURRwzmFZFoQQsCwLqqpKITqOIwVomqb8GXpftxK4XUGji6iPHexqMOpIxAFOzSoE7A1os69HUGyqBpmwwJkKhWuwHfOoYxt/etuXgw/9u1CAj1/zfTXUf/nvM6Z8XGFam2mXqxE08yBrTOLJ85/DidlvoGxloDAdwMop45yDMQZN0+Dz+aBpGlpaWtDf34/Ozk4EAgGoqgoA0DRNnnjLsqAoCkzTlEKn71mWBcdxpHKRqSfhu/1/o1KQa6gGm5bMJkiJRC3VdIQJITgCzgZ0OG9CQIxBwIaADVXxwHFsC0L8rwor3/HRgy3JX1kF+MS7U/2qCPytquivsx0DjrDBhAqHlXE+/084fOH/YGbpJJjQwLlSd9IosPN6vfD5fDXUjiMej6Ovrw9dXV3w+/0IBAJwHAemaSKRSKBUKsG2bYTDYbS1tQEASqWSfD/OeZ2CkSK44wc3XuBWghWLIgDYEMIGeRPGAMdZUQIhHNjCAHe8aBF70SF+Ax7E4cAEY4CmeGFZxknHqfzebV8OP/YrpwCffmf+dYxrf6sqer9pl2qgjQLLfwbTzldxeupxzM7MI5ct1JlnOpGcc2iahmw2C8uyYNs2FEWBz+dDW1sb2tvbEY/HEQqFMDExgWSyepDK5TLS6TQCgQC6u7uxbds29PT0wDAMlMtlKIoiT7LbxbizhUbz71aAlTjArv0RElOoKkN9QOkIGwImVCeCuHgD2sSrq1gGLKhchyOcoiPMP8+P+O++4w7m/NIrwM03f03Zq7/xP3POP8YYV23HBBwFTCuD9zyNjPY45hdmMXFxGhMTE8jlcrBtG6VSCY7jIJ/PS38fDAbh9/uRTqexvLwM27ahaZo8ibquAxCwbQeMAYqiIBAIwufzwTAMGIYBy7IQi8XQ1taGWCyGwcFBtLS0wLKsVTFGoxsga1GvFNVaAWMUD9QshgAcUbUOKwrhUhrYcISFkLMd3eJt8KEPDgyZ8jpO5b6Saf7xx+4LLfzSKsBf3pyOMq//U4qivc+0K1V83lahRGahj/wAljaHTLqIyYlJPPnkk5iZmYFpmlBVFZxz+Hw+qKqKYrEIxhgMw4DH44HX64Vt21heXkapVKrz3bquu4I84LWvvQH79u1HKpXChQsXkMlkkEwmMT8/j2QyiY6ODrzpTW9COBwGY8zlv1cHgEwWh1bcgm1X0UXbrgqPMQ7Uik9COLDtKmRMLmVVPAEDqgijS/wWouKaGlLpwKP5YNrGk6aovO9PD4ZP/tIpwF+8fb7Do7Z+XVM9+w2rVMPSBbSeE/AMPQswA6bhYGZmBk888QQuXryIYDCICxcuIBAIwDAMmKaJcDgMx3GwvLwMj8cDTdPAGEOxWISqKjAMU/rzlYoeh6JQFgAZO/T29mLTpk2oVCo4d+4cLly4AMdxMDQ0hN/6rd+CqqrS/TTz9W6swG3+HceBbZu1whGZfbbKbTRzJUIAYDYEBKL21egSb4WCIARMaIoXtmPN21bpLR/5SsuTvzQK8Ml3F3arTP9fCld3m1apavL1IjzrDkHvOA/bAlRFQ7FYxNmzZ/Hggw8CABYXFyGEQDgcRnd3NxhjqFQqSKVSSCQS0LQqykfRPCCg6x4YhikDLbc14JzVAjtFpnsAoKqqNON0XXfddRgYGEBraytUVZXxBwnKHSw2Sw2FqBaIHKd64sn3ryjQiiVoxBvk+6ICnzOMXvHbCGAdHFQoLlhwrMof3/aV0H2/8ArwqXdk9iuq7+sK1zpMuyp8HkjDu/5xKOE5OJYCRVGwtLSEp59+GmfOnMH09LQUTjwex8DAAJaWljA1NYVYLIZAIIBkMomFhYW6EwQAHo9HpnKioc7v8WjQNA22LaDrOnK5nEz56PdREMgYg6qq2LBhA/bv31+XaVD62Qgc1Z9oxxVAcllTqNYVHMARsB2s+vyN/7acMnRE0Sd+ByGxHQJmDQcRjiPs3//wvb4v/CTlpfw0hM8Z77CcCuCoUFoWEdz+MLg/DceqPsinnnoKDz74II4cOYKlpSWUy2V54oaHh9HT04P9+/fD6/WCc46TJ0/KYM99MsnnkwvQdU0CMT6fF16vF6FQCI4j4PF44Pf7JUZgmiYCgUAtcFyxCvPz81heXobf70elUoGu6xBCyL8bBeY6y/Iz0bkScCBsG8JxAMYkRiAuQUhhQoGNMpZxCCrCCGIMjjDAGGOM85tu2PrR+e8c/Ytnf+EswCdvyV+mcv1bVeEbYEIDC81C3/AdMK0IiCo698gjj+Do0aNIpVJYWlqC1+tFX18f2tvb4fV6oes6FEXBzMwM8vk85ufnJXCj6zpKpVIdErjy0KtCVFUVqVQK3d3dcBwHnZ1dmJqaQn9/HzweDxYXFzE7O4utW7eCc45cLofFxUXkcjkwxmT2QWDT2NgY+vv7YRgG2tvbEY1GXRiBqJl6yhKqYl9RFDdgVOUqkLVxI4rumKPqRoBaGIle8S7ExHVwUKmWvxm3Tbvy/tu/FPy/vzAW4C/enuvQVO2rKtdGLacCDh2GfhGFjvtgIQPbAgqFAh599FH84Ac/QCaTQSqVklF3NptFuVyGz+eDoih46qmnMDExgXQ6jXK5LE189WRXX9Pa2oqenh4Eg0GJ6HV0dMDv90MIgVgshkwmg1isDZxXY4mWlhaZTWzatAk+nw+cc2SzWYkpkHC8Xi8ikQjOnz+PTCaDDRs24OzZs0in0+jo6KgLDKvyE1CUehxBMokkvMzkPdP3mv2bTqaAgyyeh4IgglhfA404Z4xfc93m2x57+Ngnpn/uCvC53xatnIl/URXPXtMuQ2Ee5MQpjIu7sZS+iEK+DMdxpK+fnp5GPp+X/pWES745mUxix44dOHfu3CpT6TgOWltbMTQ0hL6+Pmm+dV2Hqqro7OxEpVKBoigYHBxEuVzG4uIiDMPA8vIyMpkMstksPB4PZmdnUSwWEYvFpPn3+/1ob2/H8vIyCoUCvF4v1q9fj7NnzyKTyWBoaAjlchnJZBLxeLxO2IxVFYBihaoiMTCmAOBSsdy1hmZfV19TUwxUrUgWL0BFqKoEwoTCVS/j6htes/X2f/vui3fO/dwU4H+/X2jFSvGvdc33RtMuQWE6ksYxHE78f1hInsdyMoulpSUsLCzg/PnzSKVSMAxDmsjW1lZs3bq1DtAhOHdpaQmGYcjTQSCNZVmIRCLYsWMHEokEbNuWEb1lWVheXoaiKNi4cSOWl5eRTCalJcnlchBCQNM0LCwswDAMLCwsoLe3F+VyGS0tLQiFQlhYWJD4w/LyMkzTRKFQwNzcHDjnCIVCMoZwA0eqqriUltWyAdS9xi109/9TFEVaFco43LFERrwABSEE2RgcYUJV9CAg9ly3808fePjInfmfSwzw6VsK/8Wj+T9esUpQmAfpyji+e/H3kCvPwzKFLMQsLy9LRC8SicgT4vP5sHnzZhSLRRiGgVQqBV3Xce7cOWkRqmheQAZ62WwW/f39iMfjOHv2LCKRCBYWFmTKyBhDZ2cnWltbUS6XMTs7i3Q6LT8zmflisVqB9fv9GBsbk5+RAsX29nacOnUKlUqlLnVjjGFoaAjd3d0IBoPo7++Hx+OR2IPj2LDtldigMd1sJJtQ3YGqkfRs6lNNp0owEQKD+EO04SrYKENXfaiYxX9tCfjf+LtfYObP1AJ86l35GxWuf94WlsKZgqKZwHdO/zEWsidhmVW/WCwWMT8/j0KhAMYYWlpa0N7ejvXr1yMSicAwDLzwwgvIZrNIJpMIBoPIZrMQQqBYLGJoaAjBYBCdnZ3QNA2BQABerxeZTAaLi4tIpVLIZDIS4iXz7/F4sLy8DMMwUKlUoKoqNE2D3++Hz+dblTpWKhUsLCygVCqhXC5j/fr1yOVyaG1tRWtrq0Qk6SqVSigWi9A0TYJMXq+3FuVzefKbpYtuN+D+94p1YA2uhRSvii0UcBp+rIMH7bCcCjyaf12xXHQefvHOR35mCvCZtyX7uOr9Z8Z4xBFVrt3Dp2/HuaXv1Cp5DIqiYHZ2FpVKBZxzeDwehEIhbN68GfF4HJVKBTMzMygWi8hkMigWi6hUKrAsC9FoFD6fD+l0WmYFBOSEQiHpv915PLkRVVWhKArC4TAAIBqNYnBwENFoFGNjYxgdHYXf74fX64VhGFKgdMo7OjoQi8VkvBGJRCCEkCQTSjsLhQIKhQIGBgbgOA7C4TAURZEAFVyNJ40BnvtrwhncuAFjAOf1LqQaE3BYKCInzqCV7YYCX405pV553bbbDz989M5zP3UF+Pg1QtVb8RVV9e6y7ApUxYfnp/4PDk/+LXQ1ANu24fP55Omky+v1IhaLobu7G5xznDhxAoVCAfl8Xp4Ur9eLYDAoAR463ZxzLC4uIplMSmWgk02nWNM09Pf3Q1EUBINBhEIhdHR0YHR0FNu3b8fo6Ch2794tq4aRSAScc+TzeRSLRSkIRVGwsLAAn8+HfD6P8fFxKWzLslAsFmGapow5UqkUCoUCSqUS+vv7V1URV4SLusqm++uqMjgyAFzpa1jJHFZ8NkfFScAUy4iwPRAQ4FxRGNg1r93xZ1/7zpE7c69EnuorVYBgX/H3NMV/o2mVoHAPppefwBMX/xIK1+UNFYtFLC0tQVFWavqcc/T39yOfz+OHP/whCoWCpHUVi0XYto1CoYBoNAqv14vl5WVYloVSqQTDMGT+n0ql6mhddMXjcXR1dUEIgWg0Ck3TMDw8jK6uLiiKglgsBtM00dLSgpGRESSTSenHT5w4gWw2i1KphHQ6DY/Hg0qlgkKhgL6+Pvj9fkxPT6NcLsPr9SKdTsMwDNi2jWQyiQ0bNuDMmTMIh8PYvHkzCoWCrCuQiSdyyoppZw35P5pkByvEkjq8g/uQFk9hEaPowE2wHQO66uurmIXPAOKdr6Qf4RVZgM+8I7uBKdq9Qjg+MI6yuYxvnvg95CsLULgm07mFhQVomoZQKCTBmXXr1iEcDmNhYUGafqr8+f1+qKqKSqUiS7e2bSObza5C/+j/qaqKcDiMYDCIaDSKffv2YfPmzRgYGEBfXx9GRkbQ29uL7u5udHR0yOyBIv3W1laEw2F4PB75vm6eAVkvXdfR0tKCaDQKXddlJkMCtCwL6XQau3btwuLiomQpuQs+RFEjN0MHo5F+ViWPoJY2ctdrRF3cXv3dHAV2GkFsqMUDBlRF33xgS/HMd1+869hPQQEEe812+6Cu+rbajgGVe/D4+TsxnvgONNUnbyKXy6FcLiMQCEAIIVG+WCyGw4cPY3Jysu4BktJEo1HpjwmsIcTNXeVrbW1FPB6H3+9HV1cXxsbGsHPnTuzevRsDAwNoaWlBd3c32tvbEYlEJFFU0zQEg0F4vV6peLquo7W1FYFA1XWVy2UUi0WUSiXpZui+YrEYbNuGYRgoFAp1ZJVyuYy5uTls2rQJ6eU0/H6/zCbq8/vm4M8Kr4BSPzcwRDDzSoBICiBgoIxZtGIfeFVpGIDLb9j2p/c+fPSuwk9UAT79rtvfrin6RyzbYAr34ELye3hs/C+gKrqkb+m6Lk07Vewcx0FfXx9KpRKmp6fryJpExozH49JllEolmXqpqirNJ53aDRs2oLu7G52dnRgaGsK2bdtw2WWXYWBgAIwxxGIxWdvXdV2CRF6vt44hTEpIjCI6zZlMpq7gQ0UiQhLL5bIkl7hNN7mp9WPrMTk5ia6urvoA7iXMfb2CNHcFqxQICspiARwqQtgCR5jQVV/Ysk3fwy/e+dBPTAH+9/uFv2xa9ypMjQsImHYRD536TyhaS1CVan1eUapVvlQqhUqlAr/fj9bWVnmyKYhzm3O3QAKBAIrFoiy6kIA452hvb8fQ0BAGBwexbds2RKNRrFu3Dlu3bpWUcHI1zXwspWv0u9yYAcUnlB4SyEOBWjQaRTgcRjwel/hBoVBAuVxe9ZzIZYXDYTjCQSQSkfHKKgBmlQVoDhQ1Zg6rFAgMRXYRIbEVGiJwhAXG+Nbrt93+jYeP3rX4E1GAV224/SO65ntbNer34tnpv8WZxX+GqnhlFMsYg23byGQydTk24e/5fB7lcnlVPdwNhFAFrqWlRfrmeDyO/v5+bN26FRs3bkQgEMDo6Cja29vR1dVVy7+FdBkUnZPZp6zBMAx5st2NHoQbEKxcLpdRLpcl26hRUahoZds2TNOUAA4JJpPNYGz9GLLZLDo7O1cJjYAeNwu5UcDNSKiNaKLbOtgow2JpRMQ+CDjQFI9mC3voit/8i688+ugd4sdSgE/dnO9kKv97CBFkjCNbnsYj4/8ZtjCkaaKTl0gkUC6X5YcjCNVxHOlXmyFj5A445/D7/QgGg5IU0tfXh/3792NkZATxeFyabEL0SPHoRJJwKUUkl0MpXuNrCDcIBAJgjCGZTCKZTEpQie4hn88jm81KOLqtrQ2qqspilRvVY4xJl0WK5RbuSupXzwmgnyWlaoYjNFoJxhggGAy2CD8G4UUPbGFC5eqImij98OEX7zr/Y6WBTGe/p6veDqOW9h2e+mvkKrPQFP+qIIhydp/Ph87OTsRiMUxOTmJ2dlZCuY0fXlEUaJomT2FPT4+0ACMjI2hvb0dLSwtaWlpkZkE/6zavdLIsy5Imn0y2m+zZyOylz0Wv6+jokPDu9PQ0fD4f5ufnYVkWLMuqYQR+WRSie3YHq2fPngVjDD09PTIYbjy9pBC2bUusgOoBpCRukksVH8Aa7oABsDHH/hEBsR4MGjhTOWPm7R//uPi3S7GL1Zc6/WD89yzbBOcaEoUTOJf8FjTFVydI8vt0AizLQjabRUtLC3K5XB1nj4pApCi2baO7uxsDAwOS8x8KhaQVoFQyEAjIB+V+2CQA+t2qqko2D4FFjadIURRpqSjToDStVCrJk00VRo/Hg0RiEX5/EJFIFJFIFBcujMPj0SV/oPGan5/H1NQUenp6VmUyzS6yCm7GcVVR3FaA1/EI6t2ChpKYwDKeQgwHYNoVKFw7EDibPwDguz+aBfDgd+XpZx4cmf0iDDsHTfHJD2IYhizvUsAVi8Xg8Xhw7NixVV03kUgEvb290uT6/X60tbVheHgY69atQ7FYlIUjgnZbWlrWDIKow8fNENJ1XcYAdLJIUShGIL9OP0+v7+7ulqBUpVLB0tJSDQksIpPJYXk5jdbWZfj9Xsk7tKz6z6SqKgqFAo4ePYqhoSF0dHTI+Icym7WCwkZrUg8GiTUzCVarPi6xhxERe8Ggg3OVM+fSVmBNBfj4zQtBCPZO26n2saWKZzCeeggq99TBmG4oV9M0eL1eeDweBINBid/Ta1taWjA4OIhNmzZJyJdOfTwel18Tjk80cBIQCc3j8cjUjJSChEs0MsuyZFBJRFN6T3IRhPG7WTqENQwMDEglME0TsVg7ZmZmwBigqtXO4mKxhErFWPXsKAVeXl7G17/+dezbtw9bt25FpVKB1+utYx67YwN3D8JKrUCBEKzGNLKbxgakJwwqKmwSGTyPqLgKll0B48rVgQvGFgBHX5EC+PXgAU31jFm2AZV7cS75LZhOXp5+aq8mxIzMVy6Xw+DgIKanp+saLNra2rBjxw50dHRgYGBAAjTU40fYPN0UxQaN9XQqvRJq587VOeeyYmiaJjRNk8Ub+nxkLah3MJvNwufzyYg+EAggm80iGAxi3bp1EpFkjGFsbAxzc3Py89BnIYvRGNiSqT5z5gxKpZIksVSJqrY87W6ySCP7uFrsEqvIJM0sIhMMnCtIiycRsfdBQEBXvJ6KWXgPgA83dT1rEwXEf2A1SLJoJnB66etVdmpD3uv272QJFhcXEQqF5I14vV5cd9112L59O0ZGRhAKheD3+9HX14fe3l6Ew+G6tmsCktz1cXddgdyKG+TxeDwS2qVqHxWXgsGgzPF9Pp8UAqWA9F7Uc9Da2opSqYRMJgO/3y+zj3K5LHN7qkZ6vV7prsgCNj6jXC6HpaUlnD17dlXgt1alkN6zeu+AooimLqPxD4eGAj+FIjsPBhWWbYIx/rbP/fZy68tWgM/dUl7PufpqyzGgMB2T6ceQM2bAXFkjwb7NEK50Oo18Pi8fxmWXXYYNGzZIk9vW1obR0VH09/fD6/XKh0eBm3twA+dc5vikCHRS3H/oRNOJJ39L70++l6yFx+ORvAB6D5/PJ+sSlAIuLi5K1jLFBIlEAolEQgrR5/Oht7cX8Xi8KeM3kUhgamoKMzMzuHjxokxR3cBUs9Pd+GeV2W/IbBhjYJwDsLHMnwQDhyMsqIqn17Q8b3jZCmDB+Q1N8QSFcGA7Bs4l/0VSh9wn1Z1yua9KpYJcLidP4Pbt2+E4DgzDkP6coGNdr1YRyd+SgBq5/u6Uj/J3d6BH1qJQKMC2bXg8Hvk7KbqnyiK5GuIpkPApDXMcRwaShDkQRVxRFMkeyuVyME0TwWBQKo37/qQ79ftRLBbh8XjwwgsvSJZzM3/eDAiq1gaUOtCtsbzs/n+caygoL8JgSTBUx9sx4G0vSwG+drNQBMSbHeGAcw3L5XHM55+T5d7GaHctjnulUkGlUsHAwICMrHVdlxCvOwcnpXKbRlIwd+3cnXm4i0VkysmsuxWGhEoKQ68jxaF7IOE1+ud8Pi9/ptpWbkLTFFiWiXK5jFKpSmgpl8uIxWLo7OyUaag7VdU0DRcvXsTCwgJ+8IMf1Lk0dyrYCBK9HKuwKpNgCkyWQp4dB4MK2zEBhqs+cUuh9yWDwAm9sp4z5TLbNqBwL6bSj6Ni5aByb52poRtYMyCp+bBQKCQFRf7XcRxUKhVZErZtW0brbnq2YRh11Ct3nk88QarskbKQ+6A2snw+L4VMSkCooGVZMtMAgGAwCMMwEIvFJCHEtm3Mzc0hFoshm81KkoqqKjBNW6KQdKL9fv8quJuUmZThyJEj0HUdo6OjiMVi8t4bi0Lu5+0OqBu/1wxVFEIgy55HBFdBCBua4m2FXbwewN9fUgEE7Bt01e81rDIsp4yJ9PdrDQmsCYtlxU+rqipNPAmKqFl0+gOBACqVCpaXl+H1eqUfJOF5PB55+omu5fbvZPrpQdLnKZVK8tR5PB6J09PvoHTUMAzoul7HCXQcB+VyGZpW7VWkNJNzjoGBAZnq5vN5hMNh6LoHpVIZjrOSn5OiUrbQzCq6hWqapmyI3bJlC/r7+2U/Q2NxqBmbqLFM3kxpAAUFdg4mEtDQViOp4jcaFYDXC18wgB1whKimE+XzSBRPyuiftM09VIFSK9u20draKk9TIBBAJBJBNBqta+6gIK5UKsmGELIWhUKh7ubJ9LpvjBSgXC7Lk0PWJJvNIpFIIJ1OSzbRSiMp6tI2ChTdsQK9nlwGAVSbNm1CR0cH2traEIlEZAGK7p+Ucy3T3HiaFUWpyxYoo2hWKXT/LHEfmyGPq7ABwWEhgzw7CQaFxu3t/sub09E1LcBf3ZyLgan7HccEZxqWCsdg2nmoindVBOou6nDOJTtncnIS8XgcsVhMwqS5XE523LrTIHqQFHBR6kg5vDtOoIkhhPYJIVAul+viB0VR6iJ8Mvf0PRoWRTl8NptdVZxyD5UKhUJSoXVdx6FDhxAKhbC8vCyVkDAJUuLGz+w+LO4aRFdXJ8rlCoaHhxEIBFAoFKQFXMsdNEMLV7eWkQJVh1QU2FlExTU0fa3X0dlOAN9rqgCmrm1TuNLmOBYYUzGfewaNY9XJf9IpcnPyyP92dXWhUqnUgTaFQkEKjrh3NNQpEonUjV4rFosSlCFlIwFSWddNtyKlIDdCEb0bsKLqXnWugFoHwBB65w4qyQoUCgWEQiHs27cPg4ODUBRFUt3dQZy7I8gtbLeCtbSEoaoqkskUSqUSPB4vnnnmGbz+9a9fVeNorF+slS66v+9WHs45IFSUMAHbKYGhOsbWto2r3QrQkAWIfSrXGMBg2nksFY6DM3XV6af0j77n9/vR09MDVVXR0dEhW7w459KsEv27UqlIITLGJAU8n88jmUwilUohn8/LAM/t+0jIJHQ6MQQEUeMHxQxEASMsgE4i+X3qV6D+AXpwFLUXCgVpRaqntgs33ngjNmzYAI/HU1fXd7uusbEx3HDDDXjVq16FSCQi7yGfz0MIB5qmIJfLo1Kp4NixY7hw4YJ8ns0CPXexqLGo5P58jWQYzlRYPAEDS2BQquNvgcvXdAEOsKt6alSki+PIVqZlANgIRhDvjfx4KpWSXPoLFy5ITj2ZZ4qEiX8XjUbhOA6mp6clRu5G7sgEU7GGfL87PXQcR2L/ZCVUVZV1BjrJdOoJJKK6PqV9nHOUy2WpYBQTuGsP5JZGRkawY8cOHDt2rG48DV2bNm3CXXfdhdbWVpimiZmZGfz1X/81Dh06BM5V+TkLhSI0rUo4ffHFF9HV1SXvww0RXyqYdPMhmrWqAwwOK6PEL8Ln9EMIC4yx9Xffkgh/8EuxbJ0CfPJ3RAhGcZcjLDAoSJcvwLQLULjeNEBxT8qoVCqYmpqSWQD1zYVCIenXaTSbbduIRCLQNE0SSHbv3i1HuNGpJECIzDL5fxI+uRMCaKhziII6EhqdbkItySXQa0qlUl05uTpPYKUmXywWcf78eVy8eBGTk5NYWFjA6dOnUSqV4Pf7wRiT7x2LxfCe97wHvb29+OEPf4gHH3wQe/bswZ/8yZ/gv/23/4Zjx47BtjWEw2FUKgay2Qx6enqg67qsPzT2B7oZR+6CmPs17kJWVTkcF5EUqPDp2oAKG5wpvYbwrQdwuE4BdLvcZoFHHeFAYRqSxVMQcFa9uZvI4A5EUqmUxMLJ76fTaVnbJ0YtnTq64a1btyIajcp0y40hkKl3N3+QCyETT61k7oIU0dIKhQKWl5eRTqcxPz8vwSEaMTs2NibTP5pXkMvlsLCwgEKhgCNHjmB6elrm/mT5KIZwWy6v14t3vOMd2LFjB5aXl3Hs2DEUi0V87Wtfw6tf/Wr8/u//Pm699Vbk80X09PQhlUrDsqr30tXVJdPMRn/eGKu475X+vVYJmTEGJjjKbFqOtOdcVSFE/yoFsGwMK1wN2Y4FAQup4mkoXF1l+t1RN0G3uq5LeNMwDAmd5vN5pNNp+Hw++Hw+mSdPTk6iu7sbg4ODskM3Go3C7/djfn5emnFFUaDrumTikgCpY1fXdQnUtLa2SuDm/PnzSCQSsoeQeAi2bUuuQTgcxv333y87iGdnZ+tK21Skuvrqq3H48GHMz89D13VZFKJWNLImGzZswI4dO2Ts8Id/+Ic4fvw4Dh06hMcffxx79uzB3r178fjjjyMSiWBqakq6ofb2dlmNpExp1bwA18lvZEE1YxCtKIECky3BRgEKAuCMwxL2VgD/WKcAQjjbOFNgw4ZhF5A35sC5Unfy6UOoqiorge6OF/KdwWAQqVRKwqvuPv5MJoN4PI6WlhYsLCwgEAigt7cXoVAIuVxO3ggJmLj6ZA2IRUS5vmmaSCaTmJubQ7FYxJkzZ5DJZGTQR+9DyGE6nZZzAhqniwHAtm3bsG/fPtx///3o7+9HIpGQET9ZgZ6eHqnQhH9cccUV6O3tlU0x4XAYl19+ORhjmJ+fx7PPPosbb7wRzz33HFpbWyXi2dHRUXMJK0hoYzfypeoFazGI3dbAZkWYPA3FqVVowbauDgIFIiRk0ymhZCXllp3GX+qeuNU4Ro0gWEqhGnN/Ch6pC4gi+Hw+L3mFxPJ1EzJ9Pp/0kYwxzM3NyQLP0tKSnPtXKBQkt5+KTWSdGqnca3H1n3jiCViWhYmJCWnmNU1DW1sbrr32Wrzuda/DxMQEHnzwQVy8eBFtbW3o6+uTGYXP50Mmk4HH40F3dzeuueYaPProozhw4IBsj4/FYlhcXJT4iZs86h5c5Y63GpFBd+bhnoReByAJBgdl2MhV0cDqfyOrFYCxLdU34yhbSVhOuSkaRYAM4fWapklYlgAWQv2oi8YN6/r9fpRq42CoNjA7OytRPHIr4XAYXq8XqqoikUggHo9LeJksyfz8PKanp6GqKkqlEmZnZ6UA6MTTKb0UauZ+qEePVokznZ2dEuCKRqO46qqrsG/fPrS3t8tsoK+vD2fOnEFbW5t8fVdXFzo7O2UvYyQSQX9/P9rb2yXzKZPJoL+/H1NTU+jt7a2zrpfszVqjTtDIGq6Dkmszi0ykqqvxhAUwDN19iwh/8Ess61IAERXUaGAuwbAKUBWt1q7M6kgfFIwReYL8LFkHSt0oAtc0DYZpQlUUMABG7VRxznHmzBnZKUyQKHX2RiIR+P1+JJNJibJR5K7rOtLptFS6ZDKJUCiEnp4eeDwenDp1Sk4EWeta64FTCtrW1obLLrsM1157rRwPQ4BRMBjE3r17cerUKWzfvh0DAwPStRCZlQpMIyMjstA0ODgoB1t4PB50dHSsmnzmjuybBX0vt3GkShDhcJiAyZOAQz/PQqZTXZ7pxgHsFa+hyEJHY5sS/U1TswiIIXCHfBmZJGIFM15juSgqYrF2lCtlnD9yAc8/9xymp6dl2kZ8wkKhgEgkgra2NpkaUhyhaRo6OztRLpdloDkwMAAhBM6fP4/Z2dk1T/3LGpvCGC6//HLs2bMHGzduREtLC4rFovTRFOxqmoY9e/ZgeHhYpqHf/OY3cdddd+Haa6/FZZddhpGREYyOjqKnpweFQgEdHR04dOiQtH4EYDUieo3Wdy3mkFtJ3LTy1TJT3CiB4P7qYEMVAO6+RYQNFEeEsMBQJYBWQQN9lXmh6J8ElcvlpDsgYITQNPfWDiYATdfRGolgbn4OC4uLOHHiBBYXF2XfPQBZeatUKhJkovchHD8ej6O9vR3hcBiJRAJPPfUUzp8/j5mZmR9L8G4K+Zvf/GYMDw/L+QGNnD1qaF23bp08AJxzbNq0CePj43jhhRcQDAblsxoaGsLExARCoZAcXeP1eusg68YJIs3wFzdtfC16eeOYGYChwmYgqiYAnCktim2OAEhxAKiaAxaSL7YzdTUAN1GTABOay++O2Ok1btiSBEjw8cTUJM6cPYuTJ09ifn5eRtZU6qUcO51OI5FIYHx8HHNzc0gkEhJtDIVCGB0dhWmaeOyxx/DII49gcnLyFQm/EVen2kM0GpWFJndTqXurCNU4qF/BDUT19/fj/e9/P8bGxrC0tITTp0/j1KlTiEQikptA8U5HR4dUOsq23CDUWjSwRgZQMwi5MRNwWLFa74UAZ4rmwA5JC+BRIUouibM1uKL0wQj4YIxJP0wnnUwjfZgq/i1kSkcj1zKZjHzA1PxBN0FZBvUIUP5OAVihUMDBgwfxjW98o24A1Mu93JQwUhqv1yuRxFSqWqwhCJpyf1KUSqUi291oZiENvCTE873vfS8eeeQROaSKeh8TiYSExHt6eqRLWasI5LYM9XRxvipTWCsW4K65RbLw71Tlrb6Sh+YecMAYk/P7CQUk8+M+icViEcViEfF4XHbV2raNeDyOYDAoZwGXy2UkEgkZuBWLxTqG8OLiIh555BE89thjkvf3o15UUGrcBkJEFne3k9v1uOFowzCQyWSgKIpsZSOkcHZ2Fnv27EGpVML9998vx8tomiYVqbu7uy4DcPtxd9rnFmojCaTRbayFDTDGsFZzmLqGfVxFNnSbKcrp6UZoJEyjD6IPurS0hIGBATlhg7Z3UL/92bNnMTc3t6qNrJFW5e5AahRoY2n2paL/xry6cXcQ0cuJ7aOqKvL5vISziZBC0DAJNxAIQNM8SKUykiBDsxCJI8EYg9frRUdHx6qxMY334R6m2VhmbrRkjSmgfC7iJzQjyK0I9ABpbp5t29JHNwYkMzMzuOKKK+RDU1UVJ0+eRD6fb1pRu2Q7s6Jgw4YN2LBhA44dO4bTp09LOJoe7st9H/cDJ0YQpbeRSKTOGuRyOWnRqCGW5heTkMjaUXBq2xZuuOEGDA8P47nnnkNPTw8uXLggn2UoFJLvt5biuptfGhWeBO1WmEYlcGqDqtkaIyHdSGDdaxoHGLjTE3frNf0ZGRmRyJx7MhgNVEgmkzhx4gTy+bxk1PwoV3t7O97ylrfgyiuvhNfrxV/91V/hn/7pn6T5drddXSr4IwWmwLNSqcj9Qj6fD319fXWr5ggAc88aoMoi3Q/FOU899RRaWyO45pprkUolMTk5Kc362bNn0draWkcAaWx6bQzo3GhgYzu5e93dyhaz1T2EYpUVrEpbBQCjDME8K5MmFa5dkpjgnm1HpodQO7eZCofDGB4ehm3bOHjwoEy1GqeEvJJrcHAQbW1tyOVy0HUdt956KwzDwDe/+U309fXJErPbPzabRdCYAVAwlk6n8cY3vhE9PT1SeYlSRhNN3VgHTRx3d/e2tLRg06YNsG2r1tsnMDAwgB/84AeYnp6Wro9G4TS2ujcig41sITcTirKTte6N9hdx9ygIIRxFVUzJCLr1a1gWwj7DuQYhbLT5N4Iz7RUJxt27HwqFsH79ejkf4OTJk7BtG21tbRL4+FEBmj179kDXdVQqFRmFf+ADH8DrXvc6ZLNZWeJtluo1KgEFrBTV27aNgYEBfPjDH65r0nTzEyhApcyGFCefzyORSEAIgQMHXg1d9yCVWoZhVBtLLcuSh4CIK24zTZ+z2W6hS2Vkbnr+mn0DTMAj+qsj+xmHJaw0L1fOSAVgjAmAWStpg7rKaKz1MOnDGoaBaDSKeDyOaDSKyclJnDp1SrJviBVEJIofBaTRNE2mghSdU03hox/9KA4cOIDz58/jpptuwtDQUN3somYPx13BNE0Tmzdvxr333ott27bB6/XWxQTuz0wDLfx+v2QZUbA7MTGBRCIpySxET//2tx/C8ePH5X1QjEFWqrGz6OW4sUu1jrkJpIyz2pq+FbEpWtBqDALNWoYIjftqnUBYk4jo9jNkCmnCx7Fjx+T+nRdffFGigsSxeyntbnbDVAMg7h4BNG7X9LGPfQy9vb247777MDQ0BM65BIjqW6dWqOFU3j5w4AA+9KEPYWhoCMvLy9LME4hFSkhdSD6fr460kc/nZWZTnRMIOE51gvjFi+P46lfvQ0tLCJrmkXOI6V7cJtydfRHD+FKTxRqLdY0pI+cMjsOhCL881AzMMsoNOABjeJYz9lobDkJ6LzxqCwwn0xRoaPStjfloMBjE3Nwczp8/Lws4VBn8UU0/BWSqqiIWi0mOgLsPT1VVfOADH8C+ffvw+c9/HgsLC/IhN7sikQi2bduGAwcOYM+ePeju7paVS/csQypp0+8jLqLbwtC+gba2Nhedi2FmZhqf+MQnMDExgc7ODuh6lUfQ0dHRtADkdlFrHZRmVcFLFonAoTtdABPgXINtl87c+jUsf4i5FUCwAsWLnGnQlAAqTvqSZINmPiydTkv/3NgMQTyBtXL9SykABY6ZTEb2/xNC11jVu/rqq7Fjxw48/PDDePjhhzE+Po5MJgMhBEKhEAYGBrBlyxZs27YNo6Ojkn7u5jNQ0yoNu3YzdciaUHu63+/HiRMnkEqlsGfPHsnzP3PmNO655x488+zTUBSOfL6AtjYvenp60N7eDlVVkclkEA6HpWI1W2Xvblpt3G7qfv7NRugI4VQp4fCsuHWBUtXt1zOCnndqEyg8ahghvQc5YxJgalMlcD8M6vuj+b6NM3KrvXRqXT89VRHJrL+UUhCCRmCLOyK3LEtaGRo1m06nsXPnTuzatUuSRKhmQdAtFWMI06d/E9rnnhfohsHdU8bIAhw7dgzPPPMMFhYWEIlEcObMGTzyyPexuDgPVVVQLhnI5wtgjGPfvv2ydH7q1Cns3bt3FSrpJobQM27M/xtpYWtiHsIP1Wmr1QEYGMPzTQgh6oTlWCUG5uNMRat3GDO5HzYFUBojTwry5ufnJSXbzeh1+zkaFUM8AaKWE+zaDBenvgFqJCFFK5fLciQrAUxUO1heXsbExAQWFxfR09ODtrY2edIbh0S4zTjl+O7eBfcwKSKn0j1RsysRY7761a9icXERjmPD7/dBUVTk8jm5RDqbzeLs2bPYvn07nn32WUxMTGD37t1NfXkjz89N/mzWMNo0ToAD1YmA12KAGmP4zCoFUFXPrGWXMowpPgCI+sZqg4dYHQJIJ8RdsaJRKwSTulMo+sC2bcvAjRo6KJ2jgpBpmiiVSpKcSc2lxLEnVo1bUDSIMpfLyf5AAmyIM/Dcc8/B5/Ohp6dHTv8Ih8NyPQ1NIQ8EApLIks/nZYXTHZCRsN3ROmMM3d3deMc73oHvfe97uHDhAiKR1tromCJsyx0/AcePH0exWMSFCxcwMjJSN7fIXcZtxvtv5Ay4azTNIGUBB5rdCSZ0CGbBdmzBGD+7SgHSg/8lGxj/yHHOtU7HsdHqHYHCPavICGt1qpC5dM/r83q9Mpo2TVNuCXH7T/o5Sq0oyiaMnBY/Ue8gnTgiU1BvgLvZkt4vkUhgeHgYHo8Hzz//PC5evIienh50dnYiEonIbSDEQKZx8ATzUvHHjbzRkCdiJFOGsmnTJrS1teHxxx+v9TcUwRhgWbZECck1lstlnDx5EoFAABs3bpTPyl3da5xXfCnyZyMtvL5wJOBxequhIOOwHWuJMfvMqtawO+64w2HAU7y22brFM4iA1in55G6tcu+zoQ/sntxJ/p5OuTtzIHNHLoJ8MJWD3RYjk8nI96720nkQiUTQ0dEh+wt8Pp+sxkWjUcRiMbkwoq2tTW4i2b17N8bGxnD27Fk8//zzOHr0KE6cOIGJiQnMzs5KGnkymZSEFOr9pxjGnfK6uQ+07Mpd7atiC1YtlYYcfOnz+bBu3Tp0dnair69PFowa/Tu9d7Mav7tPgw4iZSnuoFtVFSjMC4/VD6A68APMOf3he4NLzYtBDM86tW0VHqUFbf4NyGem6phBzVIR0nAy1SQwWu5IqVg2m8XExASy2axcEkk/S/6RXAkAjIyMyKJPqVSS62aocYNzjqGhIQQCATm9izaDk6/O5XIIBAIYGRlBf38/YrEYvv/97+Opp56SXcz9/f3o7OxEoVCQLoUyFsI3fD6f5Do2Nm1QX9/KksiVCFzXVTDGYRhlCYQFAgHZQxCPxxEOh2U9gUi1a/EBms0PcGcmddRxONBEFJoTh2B2Fd0VeJ65FkrUKYAG9oxpGznGeIgxjo7ADlzMPHzJ9Mw9nLm9vV3y9zKZTN2cfvLrxWJRDmN2aztZDr/fj+7ubmzfvh0bNmyQTF+aDn7ixAm5miWXy+HcuXMIhUIoFAo4fvw4HnjgAZw/fx7xeBx79uzB4OAgXvWqV8n2q927d6O7uxvf+ta38Pzzz2NxcRGFQgG5XA7xeBzlclkGd+5UkJpOiRHkRhgJF2hGNLVtB5rOYVsOLly4gM2bNyOVSmFmZgY7d+4EYwyJRELuImy2Cb0RE2jEC9x4iPv1gtnQ7R5wEYCAVd1hDPWRNcvBy5O+2WBf8ajCvVcKx0bMvw2a4oGolQobqUruIc80o49zBR6PD7btYGFhHmNjYwgGgzh06JCM3Ddu3IjOzk5JuiB/TvOCaZRcqVTChQsX5FbRRCKBU6dOwTAMxONx2SHU39+PiYkJfOc734Gu69i0aRNOnjyJqakp3HjjjXKDBwlnYGAAb3/727F+/Xo8/fTTcvSLoihIJBLweDzo6+uTwysps2hcNO0+caQsbmCqdl5RKZtQVQ1tbdVVdt3d3RgfH8f58+cxNDQEXdfR3d0tG1AJ9yDwy101bGxHbxwLU3c4IaCbg4CoblC3bCPlgXN4TQW441FmffqWwnc541cawkDEuw4tniFkjPHaBsy16+r0YTwevTbx0wPGgNnZWfT19UmAJZfLyUaPbdu2yeYPmshB2pzL5TA1NSU3iy8sLOD48eNYWlpCKpXC8PCwHFJNI2L2798vA819+/Zh586diMfjyOfzMrp3s5l27dqFbdu24eLFi3LsW39/P5aXlzE+Pg6v14vW1lYZR9DIGTeNiwRPM4brpqYJwLaFxEKIWEKTUAKBAC5cuIDh4WE5NcQ9tMptDdyBoTv7alxlT7GVEAJc+OA1RgHYVQTQKr3wwS8Fpi89I0iwhy3H+HMAiq6E0BO+EunE2TULQZT21Qcx1e+vWzeKfD4nZwVEo1HZhJlKpdDa2irdBy2Povc1TVO2ZQkhMDc3J4dHpNNpLC0toa2tTUbq7o1dGzdulMEVIYX0OWkriRtjHxsbw5YtWzA5OYmpqSls27YN/f39OHLkiOxkJuFRf4JbSBQXGIYhcQl32icE5KwEAnbK5TKWlpbQ09ODTZs2yfnK1F3kJoQ02y/QOHVkFTOK2dDNfqh2R83/6+CM/etLMoLaNd+zS1bxjKp4Ngphozd4NU6nvgLHscG5skoR3GAJ/btqLjk4FwiFgjLNIi1NpVKS9UuBYxU8WZkhVCwWJYGSND+ZTMrt3ZOTk5ienoau65ifn8eWLVuwd+9e2RVEbeJu0gRZAMo66FRSC5vX60VLSwueffZZvPrVr8bo6Ki0Ls18M90voZGEKDY7KBTruIXLGMO6deswMDBQx7tsVv9fiwG01u8STMBrbAITGsBMmFalrDD+Ly85J/C9X2RlzvBNhSuwhYWodwNaPetkq/haZUn3mtPqwyFAw4GqcvT3V6uDg4ODaGlpweTkpGyHpvbsRCIhrQN12bhp0gTUhEIhHDhwQJr3zs5OAFWAhTIJMo/uujsFcZTeEZvn3LlzuHDhApLJpJxqtrCwgMHBQbDa5vFmlC2yBjSkiuDkS5Wz3a4zGo1K4bvT68a/GxnBzSD5Oj4hA7jww1vZCMCGouhwhP1cT9lz5mVxAh3Gvm7Zxq0AFE0JYrDltUiWT6yZAjbwScF5dQOWGyZWlCoE7DgOtm/fjlOnTiGZTGJoaEhG1MQdoNazxsVNbjiZ8ujHHnsM8XgcGzZskPN43dgDnVTqFqb3pXQzm80ilUphcnISuq7LjWTlcrnaF9gaqVLfHVE384diGlLgRph4hRbnqw7fs210dHRgeXlZto9dd9112Llzp8Q73IzqZmymZsUet5uQLgcm/JUN0OxOCGaR+f/6W+9n9ktaAAAYLPuetm3zsKrosB0TvaED8KnRamWpgZ/WrHzpOAKcM9f2S9TRnskfHjlyRM7nJdNlmqakS7kngLpp5+FwGJFIBN3d3RgbG5PTSDo7O5HP5zE9PYupqWlZfi6ViigWq/N5VgZWeQAwnD59GocOHcLc3Bzm5uakGyCOoGM7YAIQjgPbsWXsQLUBqnzSpBFiRa0gpIYUTi6Xw+bNm7F+/XpUKhUcPnwYTzzxxCoIuBkB51IkEDfwxmsteL7ybkBUp4YaVjmtCXHfy2YFv/V+Zn/mXYW/Z4xfLmAjpPWgN3QNxjPfAIfysmbhVb+s34Hn9mGE5z/00ENoaWmRzaLubmMSPMHJZAVoIFUymZQVwlKphFAohJaWFiQSS+joaEcg0FPr8K3OHpiZmcX09DRmZ2cxP7+AUCiEPXt2Y9euXRBCSNo5oYyFQgFggKpptZ0tKwOyqI5BlUYK4EgB3D0ShmHA6/UilUrhxIkT2L9/P3bs2IEXX3wRk5OT0i0226fULO9vRv5YKf7Y0Mxu6JURCGZBVbywzeKDjdH/S9LCVcv5honyf+VM7QCAofAbcCHzLTiODcb4qqjUHQxWFxww+bpG8kKhUEAgEMCmTZvwwx/+ELZtY9++fWhpaYFlWZifn5fvS6ALWYBwOIy2tjYJ21JZWFEUjIyMoLOzE9PTU7BtG8eOHcP8/DyKxRJmZ2ewuLgo2Ty7du3Cb/zGb9TtKjRNE+l0GsvLy2CAHC5tWKbE6um+6f9Rc+q6devkcGm3AtCk8hU0NIPvfe+72LFjBy677DL4/X7k83mJQK5Vb2mM9N2E3DplgAl/+TIoIgDBDDi26UA4//CK+wL++L7QwqdvKTygqt7/aFglxPxb0eHfjbnCk3Ju8FoTKYRgUBTelFbOOZdz+GkQcy6Xw5kzZ+QDSaVS0q/SljCimFO7GQV7tFKmUCggm83B6/WgUMjjmWeeRSqVqm7YFKjtJRpEd3dXrWN3HYRwUKmYEoSS5JNKNZ2zalVFytHJRZH5JwRRURRZn6AYwr2wwj0J1OPxoKurAxs3bkBLSwSxWKz5PsCGZpxmXb+rvs8BxY7CV95RPf1ch+lUjntSwcd/tMYQ5vyVaVduYYz7OVSsj74TC6VnmnLQ6pWBrWotp9ye/qiqivn5edlwQc2fPT098Pv9WF5ellE1bfFIJBJ1NXx679nZWZw9exbf+MYD0LQqnEz9d+vWDWHDhg0ypRsdHUUkUg3sqNBEAybpM+azOQjHgVHDGNzTucisU/k5kUhgy5YtCAaDsCxLrotbWlqSQzCpipjL5cE5RyQSqW0x71w1E6hRCZplAs1igyr2b8JX3APFjkIwA4xxMIjPffDbrPIjKcBt94aOffKWwte8mv//NawSOgN70eHfg/li1QqslQUADljDfEGCWZeWliSy5ma7AMC5c+cwMDCASCRS289TFRChhxQtU2yQTqeRTCbl7D1a9EwLpcPhsNxb7Pf7sW7dOqiqKlvQ3Lw+93CLUDAEwzTgCAdWzcwS+4i+zuVymJubQzwex/DwsPxZr9crwSDbtjE8PIxYLIZkMolcLodYLIZIJCqzJIKXCUxzu1K38MkaUBDa6B6qxI9W+It7IZgFhesw7fLxsD/w1UuyrV+S7287nzF55a1VK8Cxpe19SJaPwhFmVcMaWpYawQp3SZMGR6fTaVk1dAc26XQak5OT6OvrQ0tLC1KpFPr7++UGEtrqSUge1REGBgbkfkHqucvlcnJSKFG4M5kMisWiXCHjdk3k0xVVhaZrsGwLQqzerEmkFdoivmnTJlk9pKnjoVBI8gtGRkZw/vx5jI+Po6UljLGxUZkGNnYBr9UZ5HajxKFwcwdq1hr+7LVQ7FYIZlZr/3D+8ne/wIqXbJR9KQW49b7Qccexv6opHtjCRNy/A32h62E5labImNsvNYIZiqJgYGAAGzduRF9fH7xeL6LRKDZt2iR3CZ4+fRqVSgXxeFxSt/v6+hAIBNDZ2Sl7AmhKyOjoKKLRqCRqkG+m/YOmaWJ6ehrHjx/HmTNnpMtpnGEk83tVhebRwdX62jo9aMuysLy8jEKhgC1btsiReO6qXFdXl1wlUywWceJEFUPp6OhAa2srdu3aJcfbrzX6pTEdbDxodbUAWPDYvfAVd0vfb1illzz9wMvcHfyGbR971hTOLZwpQUc4iHpGMZX/N5h2XqZ5zXiCa61BIe6ApmlyOCOxcKgcSzN2s9ksRkZGpN+mkW89PT3o7e1Ff39/3V5B2gCWy+Xk4CgaPqXret3uX6J5ucffNcKxmqrCo+kwTAOWbSOxtCS7nd1dSJSi2raN8fFxPPvsswgEAnKwtGma2L17F/bu3Su3oBJP0P18GkGeZgMj3Z+vujEeCKV/E5rVDTAHjDFHOPZ7/9M/eE6+ZKv8y1GAD34pMO0I538qigYBG0G9Fxsj74HjWC/ZvtS4E4/wd9oTQDCuG/kjGncsFoNt2zh79izC4TD27NmDnp4edHR0yOCN4gmq09MEMWIBB4NBuYuQik+0z9hd2aPPSOaVJoybZnXvQLFQQDaTQSqVQjgclp1H7pZ5skB0T9ROHggEMDY2hquvvroGkAlYlg3HEau4lu6Yyf29xt6LqhXgALPgK+2Ap7wRgpnQFA8sx/zX/Oin//VldVy9XG5+S8D3uWyx9A5V8Wy27ApGW9+CueKTmC88AQ6vqz/dbbZWWwEibiqKgkKhgHQ6LU2w289OTU1hw4YN6Orqwrlz5+DxeCSVirB39wAKCsICgUBts4deN9Ta5/OtCqrcE88Jq6f3ohNnmAbKpeowqoXFBdi2jZGREfm+jRQ5zrnsEBoYGJCvu/rqq6HrHlQqZRefEGCMN6XYrZX316WBzIZiRxHMvba6OJJxWI5ZZHA+cscddzgvq03+5SrAN5+9w3zt9j8bZ+BvhxCcMRVR73pM5b4LW5RdASFbGUPiSm/cvIFCoSBXstIMocaLwCLqpCXUjyhTtGKFTmyxWIRt25K5Q4UfInV4PB60tLQgFoshGo1KF0S+mh6yO8Aky5DNVesF2WwWAwMDMn5x1+Ybt5Bce+210HUdvb292LFjhxyaTUa3UdiNTOrGCSCNk0wcxwbjQDjzZuiVEYBZ0FUvbLty521fCn7tZc9beCUdOt85euf4a7b8WVzXfHstpwy/GoemhDBbeLw2h4aWHVerguTj3DdM/j8QCMi1axQgUsMGdeIUi0W5tcO9xtWyLPh8Pjlajk6K1+tFLBaTXbsejwe9vb3SX/f396Ojo0NO9XATPEmIlO5RcEgDq+bn5xGNRmVA6qa/k6IQN4GUde/evTL2WEFLUbeYorHlrrHS5y6ju9u9wU34i/vgz78aYBZUxQPTLj+dz6Tf/+iZz5o/FQUAgN/c+t8PVUT5zSr3xCxRQZt3E0rWEhLlF2u7hYSrCFS//dr9x70vuFgsIhqNyqFJmUxG+mHDMOQQKSKHuDtl6EEGAgGZfwcCAbS1tWFkZARtbW3o7e2VkKzbr7p3D7iLUIlEQg63ymazmJ+fl0ux29vb5WQwd+pG9QuKMTRNw44dO3D8+PFVm09X9e65xr810sLdVkAO31Js6EYfQqmbwSCHa5W47bzto//UdvEVdV2/UgX4gy+z5U+8I/sfwPh3GOM+RzjYFvtDpI0zSFWOQ+XeVf1rgIDjoCmtmla0Ebo2NTUlB0ZyzpFIJOQad1VV5Ro5MsHUX0BVRU3T0NHRAV3XJcWqUChIMgYJys21K5VKkv5NswlpMhltOAsGg4hEIjK2oICRilE0J5Dcx/79+xGPx+HxeJq2mDdr5GgkfzRuCKtuBhVgpg/B5TeBO/5awccHwyx+9CNfCTz9SuX5ii0AAHz32F2T1239s4Km+m60HQMqDyDiXY+5wuMwnNyqMXPVqFVp2s1L0zeo154WTZOwqPWauPc0nIGqb6qqIhwOo6urS1KsqfXLzdun4JJSP1psSSY/n8/L/QKpVArlclkWpajHgIAlSv1IAah0Tc0kiqLgqquugs/nw+zsLBYXFyV5xE32WMXidaWCjWNfqsOebDBwBNNvhFbcAMEs6KoPhlX8WmH66T99dOKLzs9EAQDgiuj1zyih+Aav5t9s2WUE1W6EPQOYzH0HTm1KNcBrNDK+anBBI8+N9gx1dnZCURQsLS3V0acqleqGLaq/0yBH99ga97IoetgE9xJpk04rTQClqL9SqUgWUj6fx8LCgkzpqHsoHA4jEAhIwRBr100Xy+Vy2LlzJ7q6uuT9nj17tm4drrtX0n3qm9HA3EGiAwO+zAF4M1dCMBOq4oXlVE4D9ls/9i/rcz+KHH9kBXh04ovODdv+7DFHiKs1xdtrOWWE9SF4eBRzhSeqU6eYuiaRoXHOLZk6mstLvtT9cAjd8/v9SKfTyGazsohD/pJYP9TQQeacBE9RNFkASilTqZRsKllYWADnHNu3b5dpXCAQkN1P7kIN/S7KIAKBAK644gqp3OFwGOfOnZMxRWNzh/v+mm1jpfqKYCa8ucvhW74eYA4UrkLAXrQc++23fyl4+keV44+sAADw8NG7Cq/ZetsPGPjNCteCtjDQ7t8OjxrFfOlQjR6m1AJBdslxM7RAgTB0IoG6r507d8pGStrfR7t7KJ10zykm7j4BT2TmaWoZMXloa8jCwgLm5+cRi8Uk6NS4dt4dw7gVi37PgQMH6oihFHuMj4+viZQ2jnmj95alYJjQs3vhT72+NsKHgzFuO7b1H27/UuBffxwZ/lgKAADfffETyes23/ZDxpU3cq4EbMdAu3cbPEorFkqHatAklwrg7mVrJD245wmYpolMJiObKgHgve99L1pbW3Hq1ClZayfo2L0/2L1TmHx1MpmUoFMul5OVxEwmg4sXL0qX097ejn379qG3t1duMHOvoKeIn1jGZAmSySR2794tSZ71vEAvjhw5UpeyNtYA3FlCXcrHLejZPfAt3VQDexg4UyzHMf7wti8F7vlx5fdjKwAAPHzsE9PXb/3oJOfKWxgYt4WJmHcbvEoEC6UnASbq9g81tj+TCaUBzLTunehXFCTedNNNWL9+PWZmZiT5k1wFbR0h7J26ht3z/IgIWigUkEqlMD09LQUfj8exZcsWbNmyRXISCKJ1d+mQ4IiwwhhDNpvF0NAQ9uzZ0/T5+Hw+nDt3TrbNuRWAdg+500FyB7aoQEvvhjfxOmlAddUL26rc/eEvBe78SchOxU/ouu1L/q995l2FVsa1z3Moii3KGA6/BWDAkdTnIGCDQVk1xrSRMUQCo9kARAUj4qemabj55ptRKBTw3HPPIR6PI5vNYnJyUvrobDaL5eVl6LqOrq4uicKRwIjIkUqlEAqFsGvXLoyNjWFoaEjuBnbPQSRBUSu7eypJoVBANBrFlVdeeckeSk3TkMlk0N3dXTcD2d1utgL9CtgorwgfK8I3zdIXcut8H/lJyU3BT/D6ztE7n71h60fnOec3Mca5Iwy0ebYgpPchWXkRppOTLWaNWYH7exStLy0tyUke5XIZb3jDG2RqODIygunpabl4ikbVEhxMikVpHqF5U1NTmJqawtLSErq6umQDSCgUkls86LS7F0kXi8W6vJyIIZxzXH/99S85/zCbzeLP//zP0d3djfb29roVuHXsamHBcQS05NXwJA/IaisJv9/w/cEffZ7Zv5AKUFWCv3j2uq23z3CmXsWZ4rOFgYi+ARHPJqQqx1G2l+Q28mYK4N4cTnWD6elpRKNRvOUtb5HEEAAYHR3F0tKSbK2mlbD5fF4Kj+oO9Dqa679161YcOHAA69evR1dXVx01jBBD6vahYhXNCSAXZds2brrppqbdQI2X3+/HF77wBTz++OMYHByUE8nqOP0wAdsLffEGaKkrAebIgM92zLv7K74/bsbt/3Eujp/Cddu9wb+zhPkGIcSCpvhgiRKini24suN/oC9wA2xRwerptVilBD09PQiFQjAMA0NDQ/D5fBLDp4FPr3/967Fu3bpVzZrEHnKPY21paUFnZye2bt2K/fv3Y3h4WG43jcfjEohygzXEK6CAjzgLlmXhta99rZyJ9FIXbRcpl8u45557MD4+LquCjnAAbkIxeuGZegfU9GUAN6pxE5gjHPsPPnzQd+tPWvg/NQUAgI8c9D9pwXyDLaxndNUHRxjw8FbsavsYtrZ+AAwqbKfStO2JAsJsNovz588DqA6LIHo4KQFx8F772tdi7969MkUjGNk9ENo9UYTKtYSvU1DmrhdQnYDqEVT8IT7hTTfdJEkrL+tBc47R0VFZzfziF7+IqakpeLwaHMcES+6AdvGt4OVugJvQFC+EEAu2Vbnlw/f6vvDTktNPTQEA4PaDgWfKRvINlm08pKk+gFVXlqwLvw1XxP8SEX0zLKcMR9R3ulKAePHixbqV9HTK3X0CVAW86qqrcP3118Pv90uUzl2KdpMvq10/BkqlsmxgoaoeWQ43rEv9hdT9c9NNN6G1tXXN+yaAqfGirePVCSpF3HPv3yExW4F/8f+BNncjYHtqZV0fbGGdtK3Sb972ldB9P00ZKfgpX/927DOF/ZHXfFUNdgrO+FWcK9wWBvxqF3oDB6BwHWnjVI1ToMggkHYCUk785je/GdFoVI6Xcy9XptPZ0dGB/v5+ObjZPXjK7T58Pj9CoSCEgNwqDgg589+2bQnENDaz3HDDDavav4QQOHv2LP7xH/8Rd999N+666y4cP34cr3/96+tel0wm8cADD0DAgmVbGGt/EzYHPgSfNQrBqpvVNMULx6ncZ5fT7/zIV9tO/bTlw/AzvD79zvzrGNf+VlP1fsMqg4GBMw1p4wxOZf8vlipPg3GGzHIOFy9eRDqdlv77b/7mbzAwMIByuYzDhw9Lzj2xfajfsFQqIRgMYmZmBvfccw+KxSIikYgMChVFRUdHHAMDfWhvjyMSiSAWa5d0MQpAiSFEwFFnZyeuvfbaumj/7Nmz+Pa3v40HHngAzzzzTN3+os7OTjz33HOyJgAALx47imuvfRXag5tw7dhHsb7zRghUI39V8cB2rJIQ1sfyI/6777iDOT8Lmag/SwW47cvBhz7x7tTVwnI+oXD1HQBgOxW06OuwN/bfsVR5Gt89/l9x4uJRCKfaXdRYbx8fH8enPvUpOI6DYDCItrY29Pf3Y2xsDCMjI1i/fj02btyIdevW4ZZbbsGnPvUpvPjii3IXYTabQ6lUxPLycq1auNKXT3OByKpUKhWkUils2bIF+/dXp3suLy/jwQcfxH333Ycnn3wSqVSq6b3Oz8/jsccew9ve9jb5vbCvE7+5526MtL4JPk8LLLu2fFv1wXKMJx3YH/rIvYEnf5Yy+ZlaAPf1qXcX36kw9S6Va/2mXVuczDSUjAxOzj+AR47/D8xnjsCqcVvuvPNO7Ny5EwcPHsSXv/zlpu+p6zqGhoZwzTXX4M1vfjNe9apXIRAI4PDhw7jnnnvk8GpaexcKheSqOL/fL/sKwuGwDAKvuuoqDA8PY3p6GgcPHsTBgwdx8uTJl3WPv/8Hv4vP/83fopAWeOF7No5+30Y5q8FBlQVVI3AWheN8mhveT37oflb6Wcvh56YAAPDfb8l3+Zj6Z2DsfQrX/GbtRKjcg5KxjOMz/4Knzx7Embnv4Y7/+jHs3n05/svH78Dhw4df8r19Ph/GxsZwww034N3vfjdGR0dx6NAhPPTQQzh58hR03YP29pikmbe0hOVYGRo8dcUVV2BhYQF/93d/h4MHD2JmZuYV3d9NB96F2//jP+D4Dy2kFxwoWnV2gsJ1Gtn6oG0aH/3IfaGjPy8Z/FwVQFqD9+S2KUK/E2CvV7gKtyJYdhkXFp/E0K4yujca+MCHfhvJpcwrev9QKIRrrrkG73vf+3DVVVfh4sWLePTRR7G0tCTZRUQW9Xq96OzsRG9vLz7zmc/gH/7hH9Y0802tkBrAaNcB7B35bYx0XAtVBMBUIQVfm9Z51HGcj972Je+DP+9n/wuhACuKULqBC/4hBtygcA2WU6lG6lyHbTuAJ4sXxr+B58//E84v/AAlI/2Kf8dll12GP/qjP8LNN9+MI0eOYHJyEvl8HqlUCpZV3fL15JNP4rOf/SwmJibqsIk1AynFg762Xdjc90Zs6nkdulq31Cja1aqhwjUpeAH77pDPe99LtWz9u1QAuj77ntINjuAfAsQ1muLxWI5ZbUIRDJrqhSNspPIXcG7+EZxf/AEmE4eRyI3Dsisv+3ds2rQJiURC1goIb6BR9JdabMUYQyTQj57oTgzHr8Jo1wF0tmyEpnphOxZsxwRjClRFh20bANgLAvb//EUS/C+0AkiL8M7KDkVxbhGCvVVRtH4GOlU2OFNlTaFsZpHMncdk8hnMpo5gZvkFLGXPomSkmysFqyLRgaAHiqoCQsC0rFq6aGBpcVki1YqiojXYgaCnG/HQJvREt6E/thfxlvUIeNroZFcVlDF52k27sswE/ybj9r3K4tSjH/z2WOUX8Rn/QisAXXe9Mx1RFd8bOPBbAuJqlXsi1RTSrBIlqySJ6rIrBti2gUIlhWxpFoXKErLlGaRyExAAZpNHUTIzUDhHuKVF1hQMowKvJ4CeyA4Ui2WoLIDuyFZ4tCBi4RF41RZoiq/GZ7BhC6s6EY0p4FwDZwyGVa4wxp6BwD9bzPnanx70T/6iP9tfCgVwX594d7FfE8prALxBQOzmXOlXuAqnVkoVjl3tm6gtTGZMqe09QK1iaMvN6FW33jiJSwOn1woBCAe2sEHbljnj4FwFZ7w2P8BYBthzCuffBsRDt96jn4BrGPOvFeCnbBk0LXCZsKyrwcTlANYDGFAVD+Os1lABwBEWSRsCDtaK5xhQt2WbcxXVOfu1rtyqf1/ijJ8E+HOCicdtOM/8Mpz0X0kFaLw++TsipFrmRkewXjjWNgGxlXPeKoQ9DPBgVR1Em8o9rFk5WlRPe4qBOQLCBsRpCFZSFe0Z27HGwZVxXdFOfvDv2dKvyjP7lVKASymG34QOAGWnOMwVPQisbm13LGFrjn1a0YKWUc6ID93fmsKvr19fv8rX/w8kSVz3tMHlGAAAAABJRU5ErkJggg==">',
            '<link rel="preconnect" href="https://fonts.googleapis.com">',
            '<link href="https://fonts.googleapis.com/css2?family=Hind+Siliguri:wght@400;500;600;700&display=swap" rel="stylesheet">',
            f"<style>{CSS}</style></head><body><div class=\"wrap\">",
            hero_html()]
    if username:
        _users = load_users()
        _, account_expires = user_record(_users, username)
        _rec = _users.get(username) or {}
        _limit = int(_rec.get("limit", 0) or 0) if isinstance(_rec, dict) else 0
        _used = user_clean_count(username)
        _limit_text = f'Gmail clean limit: {_used} / {_limit} &nbsp;·&nbsp; Left {max(0, _limit - _used)}' if _limit else 'Gmail clean limit: No limit'
        _box = 'flex:1;display:flex;align-items:center;justify-content:center;text-align:center;padding:7px 6px;font-size:13px;font-weight:700'
        _box_big = 'flex:2.2;display:flex;align-items:center;justify-content:center;text-align:center;padding:7px 6px;font-size:13px;font-weight:700;white-space:nowrap'
        body.append(f'<div style="display:flex;align-items:stretch;gap:8px;margin:10px 0 6px">'
                    f'<div class="card" style="{_box};color:var(--text)"><span>User: <b style="color:#ff3b30">{html.escape(username)}</b></span></div>'
                    f'<div class="card" style="{_box_big};color:var(--text)">{_limit_text}</div>'
                    f'<a href="/logout" class="card" style="{_box};color:#ff3b30;text-decoration:none">Logout</a></div>')

    if result is not None:
        total = sum(result.values())
        rows = ""
        for key, name, _, ic in FOLDERS:
            rows += (f'<div>{icon(ic, 16)}<span>{name}</span>'
                     f'<span class="n">{result[key + "_deleted"]} deleted</span></div>')
        rows += (f'<div>{icon(ICON_TRASH, 20)}<span>Trash</span>'
                 f'<span class="n">{result["trash_deleted"]} deleted</span></div>')
        if result["all_mail_deleted"]:
            rows += (f'<div>{icon(ICON_MAIL, 16)}<span>All Mail</span>'
                     f'<span class="n">{result["all_mail_deleted"]} deleted</span></div>')
        body.append(f"""
<div class="card">
<div class="success-head">{icon(ICON_CHECK_CIRCLE, 28)}<span>Done! Total {total} mails permanently deleted.</span></div>
<div class="result-list">{rows}</div>
<p class="field-note" style="margin-top:14px">Check your Gmail once. Done — now it is good to revoke the App Password from your Google account.</p>
<a class="again-btn" href="/" style="color:#ff4d4d;font-weight:800">Clean another account</a>
</div>
""")
        body.append(help_html())
        body.append("</div></body></html>")
        return "".join(body)

    # ধাপ ১
    body.append(step_head("1", "Your Gmail and App Password", "Only these two things are needed"))
    error_html = f'<div class="error-box">{html.escape(error)}</div>' if error else ""
    body.append(f"""
<form id="mainForm" method="post">
<div class="card">
<div class="field">
<label for="email">Gmail Name</label>
<div class="input-box">{icon(ICON_MAIL, 16)}<input id="email" name="email" type="email" required placeholder="name@gmail.com" value="{html.escape(email)}"></div>
</div>
<div class="field">
<label for="appPassword">Gmail App Password</label>
<div class="input-box">{icon(ICON_KEY, 20)}<input id="appPassword" name="app_password" type="password" required autocomplete="off" placeholder="abcd efgh ijkl mnop" value="{html.escape(app_password)}"><button type="button" class="eye-btn" id="eyeBtn" aria-label="Show/hide password">{icon(ICON_EYE, 20)}</button></div>
<p class="field-note">The 16-character code from Google. With or without spaces — both work.</p>
</div>
{error_html}
</div>
""")

    # ধাপ ২
    body.append(step_head("2", "Choose folders", "Select the folders you want to delete"))
    cards = ""
    trash_badge = ""
    trash_count_attr = ""
    if counts is not None:
        trash_badge = f'<span class="count-badge">{counts["trash"]} mails</span>'
        trash_count_attr = f' data-count="{counts["trash"]} mails"'
    all_badge = ""
    total_line = ""
    if counts is not None:
        total = sum(counts[k] for k in targets) + counts["trash"]
        if include_all:
            total += counts["all_mail"]
        all_badge = f'<span class="count-badge">{total} mail</span>'
    body.append(f"""
<div class="grid">{cards}<label class="folder-card{' selected' if include_all else ''}">
<input type="checkbox" id="allMailCb" name="include_all_mail" value="1" data-name="All Mail"{' data-count="' + str(counts["all_mail"]) + ' mails"' if counts is not None else ''}{' checked' if include_all else ''}>
<div class="f-name"><span class="f-icon" style="vertical-align:middle;margin-right:10px">{icon(ICON_MAIL, 32)}</span>Total Mail{" &nbsp;-&nbsp;" if all_badge else ""}{all_badge}</div>
<div class="f-desc">Permanently delete all mails</div>
</label></div>
<button class="count-btn" id="countBtn" type="submit" formaction="/count">{icon(ICON_LIST, 20)}Count first — how many mails?</button>
{total_line}
""")

    # ধাপ ৩
    body.append(step_head("3", "Delete everything"))
    body.append(f"""
<input type="hidden" name="understand" value="1">
<button class="delete-btn" id="deleteBtn" type="submit" formaction="/delete">{icon(ICON_TRASH, 22)}Delete all mails</button>
<p class="delete-note" id="deleteNote">Many mails may take a few minutes — do not close this page.</p>
</form>
<div class="dialog-back" id="dialogBack">
<div class="dialog">
<div class="dialog-icon">{icon(ICON_ALERT, 26)}</div>
<h3>Really delete everything?</h3>
<p>{html.escape(email) if email else 'your Gmail'} — all mails in the folders below will be permanently deleted. This cannot be undone.</p>
<div class="dialog-list" id="dialogList"></div>
<div class="dialog-btns">
<button type="button" class="btn-back" id="dialogNo">No, go back</button>
<button type="button" class="btn-yes" id="dialogYes">{icon(ICON_TRASH, 18)}Yes, delete</button>
</div>
</div>
</div>
""")
    body.append(help_html())
    body.append("</div>")
    body.append(JS)
    body.append("</body></html>")
    return "".join(body)


WELCOME_OVERLAY = """
<div id="welcomeOverlay" style="position:fixed;inset:0;z-index:999;background:rgba(2,6,23,.72);display:flex;align-items:center;justify-content:center;padding:20px">
<div style="background:linear-gradient(rgba(0,255,255,.12) 1px,transparent 1px),linear-gradient(90deg,rgba(0,255,255,.12) 1px,transparent 1px),radial-gradient(300px 180px at 50% 0%,rgba(0,229,255,.35),transparent 65%);background-size:24px 24px,24px 24px,auto;background-color:#04101f;border:3.5px solid #ffffff;border-radius:16px;padding:20px 22px;text-align:center;box-shadow:0 18px 44px rgba(0,0,0,.5);width:100%;max-width:300px">
<div style="color:#ffffff;font-size:27px;font-weight:800">Welcome</div>
<div style="color:#ff6b6e;font-size:24px;font-weight:800;margin-top:2px">Loki Gmail Cleaner</div>
<button type="button" onclick="document.getElementById('welcomeOverlay').style.display='none'" style="margin-top:14px;background:linear-gradient(90deg,#ff5e62,#ff8a5c);color:#fff;border:none;border-radius:10px;padding:8px 30px;font-size:15px;font-weight:800;cursor:pointer;font-family:inherit">OK</button>
</div>
</div>
<script>if(new URLSearchParams(location.search).get('welcome')!=='1'){document.getElementById('welcomeOverlay').style.display='none';}else{history.replaceState(null,'','/');}</script>
"""


def page_shell(inner, admin_link=False):
    return f"""<!DOCTYPE html><html lang="bn"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>LOKI - Gmail Cleaner</title>
<link rel="icon" type="image/png" href="data:image/png;base64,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">
<link rel="preconnect" href="https://fonts.googleapis.com">
<link href="https://fonts.googleapis.com/css2?family=Hind+Siliguri:wght@400;500;600;700&display=swap" rel="stylesheet">
<style>{CSS}</style></head><body><div class="wrap">
{hero_html(admin_link)}
{inner}
<div class="footer-box"><div class="footer">Made by LOKI for Gmail Cleaner</div>
<div class="wa-contact"><a href="https://wa.me/8801341572367" target="_blank" rel="noopener" aria-label="WhatsApp"><svg viewBox="0 0 24 24" aria-hidden="true"><circle cx="12" cy="12" r="12" fill="#25D366"/><path fill="#fff" transform="translate(4.2 4.2) scale(0.65)" d="M6.62 10.79c1.44 2.83 3.76 5.14 6.59 6.59l2.2-2.2c.27-.27.67-.36 1.02-.24 1.12.37 2.33.57 3.57.57.55 0 1 .45 1 1V20c0 .55-.45 1-1 1-9.39 0-17-7.61-17-17 0-.55.45-1 1-1h3.5c.55 0 1 .45 1 1 0 1.25.2 2.45.57 3.57.11.35.03.74-.25 1.02l-2.2 2.2z"/></svg><span>Admin contact: +8801341-572367</span></a></div><div class="wa-contact"><a href="https://wa.me/8801408814659" target="_blank" rel="noopener" aria-label="WhatsApp"><svg viewBox="0 0 24 24" aria-hidden="true"><circle cx="12" cy="12" r="12" fill="#25D366"/><path fill="#fff" transform="translate(4.2 4.2) scale(0.65)" d="M6.62 10.79c1.44 2.83 3.76 5.14 6.59 6.59l2.2-2.2c.27-.27.67-.36 1.02-.24 1.12.37 2.33.57 3.57.57.55 0 1 .45 1 1V20c0 .55-.45 1-1 1-9.39 0-17-7.61-17-17 0-.55.45-1 1-1h3.5c.55 0 1 .45 1 1 0 1.25.2 2.45.57 3.57.11.35.03.74-.25 1.02l-2.2 2.2z"/></svg><span>Admin contact: +8801408-814659</span></a></div></div>
</div></body></html>"""


def render_login(error=""):
    # পুরনো এক-পাসওয়ার্ডের দরজা (ACCESS_PASSWORD)
    error_html = f'<div class="error-box">{html.escape(error)}</div>' if error else ""
    return page_shell(f"""
<div class="card">
<form method="post" action="/login">
<div class="field">
<label for="accessPassword">Access Password</label>
<div class="input-box">{icon(ICON_LOCK, 20)}<input id="accessPassword" name="access_password" type="password" required autocomplete="current-password" placeholder="••••••••"></div>
<p class="field-note">This tool is only for authorized people. Only whoever has the password can use it.</p>
{error_html}
<button class="delete-btn" type="submit" style="margin-top:16px">{icon(ICON_KEY, 20)}Enter</button>
</div>
</form>
</div>
""")


def render_user_login(error=""):
    error_html = f'<div class="error-box">{html.escape(error)}</div>' if error else ""
    return page_shell(f"""
<div class="card">
<form method="post" action="/login">
<div class="field">
<label for="username">Username</label>
<div class="input-box">{icon(ICON_MAIL, 16)}<input id="username" name="username" type="text" required autocomplete="username" placeholder="username"></div>
</div>
<div class="field">
<label for="userPassword">Password</label>
<div class="input-box">{icon(ICON_LOCK, 20)}<input id="userPassword" name="password" type="password" required autocomplete="current-password" placeholder="••••••••"></div>
<p class="field-note">This tool is only for authorized users. Login with the username and password the Admin gave you.</p>
{error_html}
<button class="delete-btn" type="submit" style="margin-top:16px">{icon(ICON_KEY, 20)}Login</button>
</div>
</form>
</div>
""", admin_link=True)



def load_history():
    cached = _cache_get("history")
    if cached is not None:
        return list(cached)
    items = _load_history_uncached()
    _cache_set("history", list(items))
    return items


def _load_history_uncached():
    try:
        data = _db_get("history")
        if data is None:
            with open(HISTORY_FILE, encoding="utf-8") as f:
                data = json.load(f)
        return data if isinstance(data, list) else []
    except Exception:
        return []


def save_history(items):
    saved = False
    try:
        saved = bool(_db_set("history", items[:200]))
    except Exception:
        pass
    if not saved:
        with open(HISTORY_FILE, "w", encoding="utf-8") as f:
            json.dump(items[:200], f)
    _cache_set("history", list(items[:200]))


def user_clean_count(username):
    return sum(1 for it in load_history() if it.get("user") == username)


def log_history(username, email, result):
  with FILE_LOCK:
    try:
        items = load_history()
        items.insert(0, {
            "time": int(time.time()),
            "user": username or "Admin",
            "gmail": email,
            "inbox": result.get("inbox_deleted", 0),
            "sent": result.get("sent_deleted", 0),
            "spam": result.get("spam_deleted", 0),
            "chats": result.get("chats_deleted", 0),
            "trash": result.get("trash_deleted", 0),
            "all_mail": result.get("all_mail_deleted", 0),
        })
        save_history(items)
    except Exception:
        pass


def render_history(only_user=None, back="/"):
    items = load_history()
    if only_user is not None:
        items = [it for it in items if it.get("user") == only_user]
    if items:
        rows = ""
        for idx, it in enumerate(items):
            serial = len(items) - idx
            total = sum(it.get(k, 0) for k in ("inbox", "sent", "spam", "chats", "trash", "all_mail"))
            when = time.strftime("%d %b %Y, %I:%M %p", time.localtime(it.get("time", 0)))
            chips = "".join(
                f'<span style="background:rgba(255,255,255,.16);border-radius:999px;padding:5px 12px;font-weight:700">{label} {it.get(key, 0)} deleted</span>'
                for label, key in (("Inbox", "inbox"), ("Sent", "sent"), ("Spam", "spam"),
                                   ("Chats", "chats"), ("Trash", "trash"), ("All Mail", "all_mail")))
            rows += f"""
<div class="history-entry" data-total="{total}" data-idx="{idx}" style="border-top:1px solid var(--border);padding:14px 2px">
<div style="font-weight:800">{serial} number Gmail: {html.escape(str(it.get('gmail', '')))}</div>
<div style="opacity:.95;margin-top:4px">User: {html.escape(str(it.get('user', '')))} &nbsp;·&nbsp; {when}</div>
<div style="margin-top:8px;display:flex;gap:8px;flex-wrap:wrap">{chips}</div>
<div style="margin-top:8px;font-weight:800;color:var(--green)">Total {total} mails deleted</div>
</div>"""
    else:
        rows = '<p class="field-note">No history yet. It will appear here when someone deletes mails.</p>'
    summary = ""
    if items:
        gmails = len({it.get("gmail", "") for it in items})
        grand = sum(it.get(k, 0) for it in items for k in ("inbox", "sent", "spam", "chats", "trash", "all_mail"))
        summary = f'<p style="font-weight:800;color:var(--green);margin:0 0 6px">Total: {gmails} Gmails · {grand} mails cleaned</p>'
    sort_row = ""
    if items:
        btn = ("flex:1;border-radius:14px;padding:11px 4px;font-family:inherit;"
               "font-size:15px;font-weight:700;cursor:pointer;text-align:center")
        active = btn + ";background:#22c55e;border:2.5px solid #7bf1a8;color:#fff;box-shadow:0 6px 18px rgba(34,197,94,.45)"
        inactive = btn + ";background:rgba(255,255,255,.14);border:2px solid rgba(255,255,255,.45);color:#fff"
        sort_row = f"""
<div style="display:flex;gap:10px;justify-content:flex-end;margin:0 0 14px">
<button type="button" class="history-sort-btn" data-mode="all" onclick="sortHistory('all',this)" style="{active}">All History</button>
<button type="button" class="history-sort-btn" data-mode="most" onclick="sortHistory('most',this)" style="{inactive}">▼ Most Deleted</button>
<button type="button" class="history-sort-btn" data-mode="least" onclick="sortHistory('least',this)" style="{inactive}">▲ Least Deleted</button>
</div>
<script>
function sortHistory(mode, btn) {{
  var list = document.getElementById('historyList');
  if (!list) return;
  var entries = Array.prototype.slice.call(list.querySelectorAll('.history-entry'));
  entries.sort(function(a, b) {{
    if (mode === 'most') return (+b.dataset.total) - (+a.dataset.total) || (+a.dataset.idx) - (+b.dataset.idx);
    if (mode === 'least') return (+a.dataset.total) - (+b.dataset.total) || (+a.dataset.idx) - (+b.dataset.idx);
    return (+a.dataset.idx) - (+b.dataset.idx);
  }});
  entries.forEach(function(e) {{ list.appendChild(e); }});
  var activeStyle = "{active}";
  var inactiveStyle = "{inactive}";
  document.querySelectorAll('.history-sort-btn').forEach(function(b) {{
    b.style.cssText = (b === btn) ? activeStyle : inactiveStyle;
  }});
}}
</script>"""
    return page_shell(f"""
<div class="step-head"><div class="step-num">★</div><div><h2>History</h2><p>Who deleted how many mails with which Gmail</p></div></div>
{sort_row}
<div class="card">{summary}<div id="historyList">{rows}</div></div>
<a class="again-btn" href="{back}" style="color:#ff4d4d;font-weight:800">Go back</a>
""")


def render_admin_login(error=""):
    error_html = f'<div class="error-box">{html.escape(error)}</div>' if error else ""
    return page_shell(f"""
<div class="card">
<form method="post" action="/admin/login">
<div class="field">
<label for="adminPassword">Admin Password</label>
<div class="input-box">{icon(ICON_LOCK, 20)}<input id="adminPassword" name="admin_password" type="password" required autocomplete="current-password" placeholder="••••••••"></div>
{error_html}
<button class="delete-btn" type="submit" style="margin-top:16px">{icon(ICON_KEY, 20)}Admin Login</button>
</div>
</form>
</div>
<p class="count-total"><a href="/" style="color:var(--muted)">Back to user login</a></p>
""")


def render_admin_panel(users, message=""):
    day_options = ('<div class="day-opt" data-days="0">No expiry (always works)</div>' + "".join(
        f'<div class="day-opt" data-days="{d}">{bn_num(d)} days</div>' for d in range(1, 31)))
    msg_html = f'<div class="error-box" style="background:var(--green-bg);color:var(--green)">{html.escape(message)}</div>' if message else ""
    if users:
        _counts = {}
        for _it in load_history():
            _counts[_it.get("user")] = _counts.get(_it.get("user"), 0) + 1
        rows = ""
        for name in sorted(users):
            exp_text = ""
            _rec = users.get(name) or {}
            lim = int(_rec.get("limit", 0) or 0) if isinstance(_rec, dict) else 0
            limit_text = f" · {_counts.get(name, 0)}/{lim} Gmail clean" if lim else ""
            rows += f"""
<details data-user="{html.escape(name)}" style="border-bottom:1px solid var(--border);padding:11px 2px">
<summary style="cursor:pointer;font-weight:800;list-style:none">User: <span style="color:#ff3b30">{html.escape(name)}</span><span class="field-note" style="margin:0">{exp_text}{limit_text}</span> <span style="border:2px solid #ffffff;border-radius:8px;padding:3px 12px;font-size:14px">see more</span></summary>
<div style="display:flex;flex-direction:column;align-items:flex-start;gap:10px;padding-top:12px">
<a href="/history?from=admin&user={html.escape(name)}" style="background:rgba(255,255,255,.16);color:var(--text);border-radius:8px;padding:7px 14px;font-weight:700;text-decoration:none;font-size:14px">View History</a>
<details><summary style="cursor:pointer;list-style:none;background:linear-gradient(90deg,#00c6ff,#0072ff);color:#fff;border-radius:8px;padding:7px 14px;font-weight:800">Increase Limit</summary><form method="post" action="/admin/limit" style="display:flex;gap:6px;align-items:center" onsubmit="return confirm('{html.escape(name)} user limit will change?')">
<input type="hidden" name="username" value="{html.escape(name)}">
<input name="limit" type="number" min="0" required placeholder="New limit" style="background:rgba(255,255,255,.10);border:2px solid #ffffff;border-radius:8px;padding:6px 10px;color:var(--text);font-family:inherit;width:110px">
<button type="submit" style="background:linear-gradient(90deg,#00c6ff,#0072ff);color:#fff;border:0;border-radius:8px;padding:7px 14px;font-weight:800;cursor:pointer;font-family:inherit">OK</button>
</form></details>
<details><summary style="cursor:pointer;list-style:none;background:rgba(255,255,255,.16);color:var(--text);border-radius:8px;padding:7px 14px;font-weight:700">Change Password</summary><form method="post" action="/admin/password" style="display:flex;gap:6px;align-items:center" onsubmit="return confirm('{html.escape(name)} user password will change?')">
<input type="hidden" name="username" value="{html.escape(name)}">
<input name="password" type="text" required placeholder="New password" style="background:rgba(255,255,255,.10);border:2px solid #ffffff;border-radius:8px;padding:6px 10px;color:var(--text);font-family:inherit;width:130px">
<button type="submit" style="background:rgba(255,255,255,.16);color:var(--text);border:0;border-radius:8px;padding:7px 14px;font-weight:700;cursor:pointer;font-family:inherit">OK</button>
</form></details>
<form method="post" action="/admin/delete" onsubmit="return confirm('{html.escape(name)} user will be deleted?')">
<input type="hidden" name="username" value="{html.escape(name)}">
<button type="submit" style="background:var(--pink);color:var(--red);border:0;border-radius:8px;padding:7px 14px;font-weight:700;cursor:pointer;font-family:inherit">Delete</button>
</form>
</div>
</details>"""
    else:
        rows = '<p class="field-note">No users yet. Create the first user above.</p>'
    return page_shell(f"""
<div class="step-head"><div class="step-num">★</div><div><h2>Admin Panel</h2><p>Create users here, users can login and clean Gmail</p></div></div>
<a class="again-btn" href="/history?from=admin" style="color:#ff4d4d;font-weight:800;margin:0 0 14px">All History</a>
<div class="card">
<form method="post" action="/admin/add">
<div class="field">
<label for="newUsername">New Username</label>
<div class="input-box">{icon(ICON_MAIL, 16)}<input id="newUsername" name="username" type="text" required placeholder="username"></div>
</div>
<div class="field">
<label for="newPassword">Password</label>
<div class="input-box">{icon(ICON_LOCK, 20)}<input id="newPassword" name="password" type="text" required placeholder="password"></div>
</div>
<div class="field">
<label for="newLimit">How many Gmails can clean</label>
<div class="input-box">{icon(ICON_MAIL, 16)}<input id="newLimit" name="limit" type="number" min="0" required></div>
<p class="field-note">0 means no limit, can clean as many as wanted.</p>
<p class="field-note">Give this username and password to the user. They can clean as many Gmails as the limit you set.</p>
{msg_html}
<button class="delete-btn" type="submit" style="margin-top:16px">{icon(ICON_KEY, 20)}Add User</button>
</div>
</form>
</div>
<div class="card" style="margin-top:16px">
<h2 style="font-size:17px;font-weight:700;margin-bottom:6px">All Users ({bn_num(len(users))} users)</h2>
<input id="user-search" type="text" placeholder="🔍 Search username..." oninput="var q=this.value.toLowerCase();document.querySelectorAll('details[data-user]').forEach(function(d){{d.style.display=d.getAttribute('data-user').toLowerCase().includes(q)?'':'none'}})" style="width:100%;box-sizing:border-box;background:rgba(255,255,255,.10);border:2px solid #ffffff;border-radius:12px;padding:12px 16px;color:var(--text);font-family:inherit;margin-bottom:8px">
{rows}
<p class="field-note" style="margin-top:12px">Note: On Render free server files are not permanent, a new deploy may erase the user list. Then create users again from here.</p>
</div>
<p class="count-total"><a href="/" style="color:var(--muted)">Go to Gmail Cleaner</a> · <a href="/logout" style="color:var(--muted)">Logout</a></p>
""")


def targets_from_form(form):
    t = set()
    for key, _, _, _ in FOLDERS:
        if form.get(f"target_{key}", [""])[0] == "1":
            t.add(key)
    return t


class Handler(BaseHTTPRequestHandler):
    def cookies(self):
        result = {}
        for part in self.headers.get("Cookie", "").split(";"):
            name, _, value = part.strip().partition("=")
            if name:
                result[name] = value
        return result

    def is_admin(self):
        if not ADMIN_PASSWORD:
            return False
        expiry, _, token = self.cookies().get("loki_admin", "").partition(".")
        return expiry.isdigit() and int(expiry) > int(time.time()) and token == admin_token(expiry)

    def current_user(self):
        memo = getattr(self, "_current_user_memo", None)
        if memo is not None:
            return memo
        result = self._current_user_uncached()
        self._current_user_memo = result
        return result

    def _current_user_uncached(self):
        raw = self.cookies().get("loki_user", "")
        username, _, rest = raw.partition(".")
        expiry, _, token = rest.partition(".")
        if not username or not expiry.isdigit() or not token:
            return ""
        users = load_users()
        pw_hash, account_expires = user_record(users, username)
        now = int(time.time())
        if (username in users and expiry.isdigit() and int(expiry) > now
               
                and token == user_token(username, pw_hash, expiry)):
            return username
        return ""

    def has_access(self):
        if ADMIN_PASSWORD:
            return self.is_admin() or bool(self.current_user())
        if ACCESS_PASSWORD:
            return self.cookies().get("loki_access") == access_token()
        return True

    def login_page(self, error=""):
        if ADMIN_PASSWORD:
            return render_user_login(error=error)
        return render_login(error=error)

    def redirect(self, location, cookie=None):
        self.send_response(303)
        self.send_header("Location", location)
        if cookie:
            self.send_header("Set-Cookie", cookie)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_GET(self):
        if self.path == "/admin":
            if not ADMIN_PASSWORD:
                self.send_html(render_page(error="Set ADMIN_PASSWORD in Render Environment to enable the Admin panel."))
            elif self.is_admin():
                self.send_html(render_admin_panel(load_users()))
            else:
                self.send_html(render_admin_login())
            return
        if self.path == "/history" or self.path.startswith("/history?"):
            q = parse_qs(urlparse(self.path).query)
            target = q.get("user", [""])[0]
            src = q.get("from", [""])[0]
            if src == "user" and self.current_user():
                self.send_html(render_history(only_user=self.current_user()))
            elif self.is_admin() and target:
                self.send_html(render_history(only_user=target, back="/admin"))
            elif self.is_admin() and not self.current_user():
                self.send_html(render_history(back="/admin"))
            elif self.current_user():
                self.send_html(render_history(only_user=self.current_user()))
            else:
                self.send_html(self.login_page())
            return
        if self.path == "/logout":
            self.send_response(303)
            self.send_header("Location", "/")
            self.send_header("Set-Cookie", "loki_user=; Path=/; Max-Age=0")
            self.send_header("Set-Cookie", "loki_admin=; Path=/; Max-Age=0")
            self.send_header("Set-Cookie", "loki_access=; Path=/; Max-Age=0")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        if not self.has_access():
            self.send_html(self.login_page())
            return
        self.send_html(render_page(username=self.current_user() or ('Admin' if self.is_admin() else '')))

    def do_POST(self):
        length = int(self.headers.get("Content-Length", 0))
        body = self.rfile.read(length).decode()
        form = parse_qs(body)

        if self.path == "/login":
            if ADMIN_PASSWORD:
                username = form.get("username", [""])[0].strip()
                password = form.get("password", [""])[0]
                users = load_users()
                pw_hash, account_expires = user_record(users, username)
                if username in users and pw_hash == hash_pw(password):
                    expiry = int(time.time()) + USER_SESSION_SECONDS
                    token = user_token(username, pw_hash, expiry)
                    self.redirect("/", f"loki_user={username}.{expiry}.{token}; Path=/; HttpOnly; SameSite=Lax; Max-Age={USER_SESSION_SECONDS}")
                else:
                    self.send_html(render_user_login(error="Username or password is wrong. Try again."))
            else:
                given = form.get("access_password", [""])[0]
                if ACCESS_PASSWORD and given == ACCESS_PASSWORD:
                    self.redirect("/", f"loki_access={access_token()}; Path=/; HttpOnly; SameSite=Lax; Max-Age=2592000")
                else:
                    self.send_html(render_login(error="Password is wrong. Try again."))
            return

        if self.path == "/admin/login":
            given = form.get("admin_password", [""])[0]
            if ADMIN_PASSWORD and given == ADMIN_PASSWORD:
                expiry = int(time.time()) + ADMIN_SESSION_SECONDS
                self.redirect("/admin", f"loki_admin={expiry}.{admin_token(expiry)}; Path=/; HttpOnly; SameSite=Lax; Max-Age={ADMIN_SESSION_SECONDS}")
            else:
                self.send_html(render_admin_login(error="Admin password is wrong."))
            return

        if self.path in ("/admin/add", "/admin/delete", "/admin/password", "/admin/limit"):
            if not self.is_admin():
                self.send_html(render_admin_login())
                return
            users = load_users()
            username = form.get("username", [""])[0].strip()
            if self.path == "/admin/add":
                password = form.get("password", [""])[0]
                if not username or not password or not str(form.get("limit", [""])[0]).strip():
                    self.send_html(render_admin_panel(users, message="Give username, password and Gmail limit."))
                    return
                expires = 0
                try:
                    limit = max(0, int(form.get("limit", ["0"])[0] or 0))
                except ValueError:
                    limit = 0
                users[username] = {"pw": hash_pw(password), "expires": expires, "limit": limit}
                save_users(users)
                note = f" Limit {limit}Gmails." if limit else " No limit."
                self.send_html(render_admin_panel(users, message=f"{username} user created.{note}"))
            elif self.path == "/admin/password":
                password = form.get("password", [""])[0].strip()
                if username in users and password:
                    rec = users[username] if isinstance(users[username], dict) else {"pw": users[username], "expires": 0, "limit": 0}
                    rec["pw"] = hash_pw(password)
                    users[username] = rec
                    save_users(users)
                    self.send_html(render_admin_panel(users, message=f"{username} user password changed."))
                else:
                    self.send_html(render_admin_panel(users, message="Give a new password."))
            elif self.path == "/admin/limit":
                try:
                    limit = max(0, int(form.get("limit", ["0"])[0] or 0))
                except ValueError:
                    limit = 0
                if username in users:
                    rec = users[username] if isinstance(users[username], dict) else {"pw": users[username], "expires": 0, "limit": 0}
                    rec["limit"] = limit
                    users[username] = rec
                    save_users(users)
                    self.send_html(render_admin_panel(users, message=f"{username} user limit is now {limit}Gmails." if limit else f"{username} user limit removed."))
                else:
                    self.send_html(render_admin_panel(users, message="User not found."))
            else:
                users.pop(username, None)
                save_users(users)
                self.send_html(render_admin_panel(users, message=f"{username} user deleted."))
            return

        if not self.has_access():
            self.send_html(self.login_page())
            return
        email = form.get("email", [""])[0].strip()
        app_password = form.get("app_password", [""])[0].strip().replace(" ", "")
        targets = {"inbox", "sent", "spam", "chats"}
        include_all = True

        if self.path == "/count":
            try:
                counts = get_counts(email, app_password)
            except Exception as e:
                self.send_html(render_page(username=self.current_user() or ('Admin' if self.is_admin() else ''),
                    email=email, targets=targets, include_all=include_all,
                    error=f"Login failed: {e} — check the App Password and that IMAP is enabled."))
                return
            self.send_html(render_page(
                email=email, app_password=app_password, targets=targets,
                include_all=include_all, counts=counts))
            return

        if self.path == "/delete":
            if form.get("understand", [""])[0] != "1":
                self.send_html(render_page(username=self.current_user() or ('Admin' if self.is_admin() else ''),
                    email=email, targets=targets, include_all=include_all,
                    error="You did not tick the confirm box, so nothing was deleted."))
                return
            if not targets and not include_all:
                self.send_html(render_page(username=self.current_user() or ('Admin' if self.is_admin() else ''),
                    email=email, targets=targets, include_all=include_all,
                    error="No folder selected, so nothing was deleted."))
                return
            _cu = self.current_user()
            if _cu:
                _rec = load_users().get(_cu) or {}
                _limit = int(_rec.get("limit", 0) or 0) if isinstance(_rec, dict) else 0
                if _limit and user_clean_count(_cu) >= _limit:
                    self.send_html(render_page(username=_cu, email=email, targets=targets, include_all=include_all,
                        error=f"Your Gmail clean limit is finished ({_limit}). Contact the Admin."))
                    return
            try:
                result = clean_all(email, app_password, targets=targets,
                                   include_all_mail=include_all)
            except Exception as e:
                self.send_html(render_page(username=self.current_user() or ('Admin' if self.is_admin() else ''),
                    email=email, targets=targets, include_all=include_all,
                    error=f"Could not delete: {e}"))
                return
            log_history(self.current_user() or ('Admin' if self.is_admin() else ''), email, result)
            self.send_html(render_page(result=result, username=self.current_user() or ('Admin' if self.is_admin() else '')))
            return

        self.send_html(render_page(error="Page not found."))

    def send_html(self, text):
        data = text.encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        if "gzip" in self.headers.get("Accept-Encoding", ""):
            data = gzip.compress(data, compresslevel=6)
            self.send_header("Content-Encoding", "gzip")
            self.send_header("Vary", "Accept-Encoding")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, format, *args):
        pass


if __name__ == "__main__":
    print(f"খোলো: http://{HOST}:{PORT}")
    print("বন্ধ করতে Ctrl+C চাপো।")
    class Server(ThreadingHTTPServer):
        daemon_threads = True
        request_queue_size = 512
    Server((HOST, PORT), Handler).serve_forever()
