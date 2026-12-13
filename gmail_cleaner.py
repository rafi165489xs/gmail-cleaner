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


def _db_get(key):
    if not DATABASE_URL:
        return None
    import psycopg
    with psycopg.connect(DATABASE_URL, connect_timeout=10) as conn:
        with conn.cursor() as cur:
            cur.execute("CREATE TABLE IF NOT EXISTS loki_kv (key TEXT PRIMARY KEY, value JSONB NOT NULL)")
            cur.execute("SELECT value FROM loki_kv WHERE key = %s", (key,))
            row = cur.fetchone()
        conn.commit()
    return row[0] if row else None


def _db_set(key, value):
    if not DATABASE_URL:
        return False
    import psycopg
    from psycopg.types.json import Jsonb
    with psycopg.connect(DATABASE_URL, connect_timeout=10) as conn:
        with conn.cursor() as cur:
            cur.execute("CREATE TABLE IF NOT EXISTS loki_kv (key TEXT PRIMARY KEY, value JSONB NOT NULL)")
            cur.execute(
                "INSERT INTO loki_kv (key, value) VALUES (%s, %s) "
                "ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value",
                (key, Jsonb(value)),
            )
        conn.commit()
    return True


def access_token():
    return hashlib.sha256(("loki-cleaner:" + ACCESS_PASSWORD).encode()).hexdigest()


def hash_pw(password):
    return hashlib.sha256(("loki-user:" + password).encode()).hexdigest()


def load_users():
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
        try:
            if _db_set("users", users):
                return
        except Exception:
            pass
        try:
            with open(USERS_FILE, "w", encoding="utf-8") as f:
                json.dump(users, f, ensure_ascii=False)
        except Exception:
            pass


USER_SESSION_SECONDS = 30 * 24 * 60 * 60
ADMIN_SESSION_SECONDS = 30 * 24 * 60 * 60


def user_token(username, pw_hash, expiry):
    return hashlib.sha256(f"loki-session:{username}:{pw_hash}:{expiry}".encode()).hexdigest()


def admin_token(expiry):
    return hashlib.sha256(f"loki-admin:{ADMIN_PASSWORD}:{expiry}".encode()).hexdigest()


def connect(email, app_password):
    mail = imaplib.IMAP4_SSL("imap.gmail.com", 993)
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
        typ, _ = mail.select(folder, readonly=True)
        if typ != "OK":
            return 0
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


def delete_all_in_folder(mail, folder, permanent=False):
    # Repeat until the folder is really empty (All Mail included).
    # Normal folders: move mails to Trash. Trash folder: delete forever.
    total = 0
    last_count = None
    for _round in range(50):
        try:
            typ, _ = mail.select(folder)
            if typ != "OK":
                break
            typ2, data = mail.uid("SEARCH", None, "ALL")
            if typ2 != "OK":
                break
        except Exception:
            break
        ids = data[0].split() if data and data[0] else []
        if not ids:
            break
        if last_count is not None and len(ids) >= last_count:
            # No progress last round: try the other method once, then stop
            pass
        last_count = len(ids)
        done = 0
        for i in range(0, len(ids), 100):
            batch = b",".join(ids[i:i+100])
            try:
                if permanent:
                    typ3, _ = mail.uid("STORE", batch, "+FLAGS", "\\Deleted")
                else:
                    typ3, _ = mail.uid("STORE", batch, "+X-GM-LABELS", "(\\Trash)")
                    if typ3 != "OK":
                        typ3, _ = mail.uid("STORE", batch, "+FLAGS", "\\Deleted")
                if typ3 == "OK":
                    done += len(ids[i:i+100])
            except Exception:
                pass
        try:
            mail.expunge()
        except Exception:
            pass
        total += done
        if done == 0:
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
        if "inbox" in targets:
            result["inbox_deleted"] = delete_all_in_folder(mail, "INBOX")
        if "sent" in targets:
            result["sent_deleted"] = delete_all_in_folder(mail, sent)
        if "spam" in targets:
            result["spam_deleted"] = delete_all_in_folder(mail, spam)
        if "chats" in targets:
            result["chats_deleted"] = delete_all_in_folder(mail, chats)
        # Important / Purchases / Outbox: no box, always cleared automatically
        for kw in ("starred", "snoozed", "important", "purchases", "scheduled", "outbox", "drafts", "spam"):
            folder = find_folder(mail, [kw], "")
            if folder:
                delete_all_in_folder(mail, folder)
        result["trash_deleted"] = delete_all_in_folder(mail, trash, permanent=True)
        if include_all_mail:
            all_folder = find_all_mail_folder(mail)
            result["all_mail_deleted"] = delete_all_in_folder(mail, all_folder)
            result["trash_deleted"] += delete_all_in_folder(mail, trash, permanent=True)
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
            '<link rel="preconnect" href="https://fonts.googleapis.com">',
            '<link href="https://fonts.googleapis.com/css2?family=Hind+Siliguri:wght@400;500;600;700&display=swap" rel="stylesheet">',
            f"<style>{CSS}</style></head><body><div class=\"wrap\">",
            hero_html()]
    if username:
        _, account_expires = user_record(load_users(), username)
        _rec = load_users().get(username) or {}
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
    try:
        data = _db_get("history")
        if data is None:
            with open(HISTORY_FILE, encoding="utf-8") as f:
                data = json.load(f)
        return data if isinstance(data, list) else []
    except Exception:
        return []


def save_history(items):
    try:
        if _db_set("history", items[:200]):
            return
    except Exception:
        pass
    with open(HISTORY_FILE, "w", encoding="utf-8") as f:
        json.dump(items[:200], f)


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
<div style="border-top:1px solid var(--border);padding:14px 2px">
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
    return page_shell(f"""
<div class="step-head"><div class="step-num">★</div><div><h2>History</h2><p>Who deleted how many mails with which Gmail</p></div></div>
<div class="card">{summary}{rows}</div>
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
        rows = ""
        for name in sorted(users):
            exp_text = ""
            _rec = users.get(name) or {}
            lim = int(_rec.get("limit", 0) or 0) if isinstance(_rec, dict) else 0
            limit_text = f" · {user_clean_count(name)}/{lim} Gmail clean" if lim else ""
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
        raw = self.cookies().get("loki_user", "")
        username, _, rest = raw.partition(".")
        expiry, _, token = rest.partition(".")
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
