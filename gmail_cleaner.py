#!/usr/bin/env python3
"""
LOKI - Gmail Cleaner - লোকাল ওয়েব টুল
শুধু তোমার নিজের কম্পিউটারে চলে। অ্যাপ পাসওয়ার্ড কোথাও সেভ হয় না।

ব্যবহার:
  python3 gmail_cleaner.py
  তারপর: http://localhost:8765

মুছবে - টিক বক্সে যা টিক দেবে তাই:
  Inbox, Sent, Spam, Chats - এই 4টা, তারপর Trash স্থায়ীভাবে খালি হবে।
"""

import imaplib
import html
import os
import re
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.parse import parse_qs

# Render-এর মতো হোস্টিংয়ে PORT এনভায়রনমেন্ট থেকে আসে, তখন 0.0.0.0-তে শুনতে হয়।
# লোকালে PORT না থাকলে আগের মতো 127.0.0.1:8765-তে চলবে।
PORT = int(os.environ.get("PORT", 8765))
HOST = "0.0.0.0" if "PORT" in os.environ else "127.0.0.1"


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
            "trash_folder": trash, "all_folder": all_mail,
            "sent_folder": sent, "spam_folder": spam, "chats_folder": chats,
        }
    finally:
        try:
            mail.logout()
        except Exception:
            pass


def delete_all_in_folder(mail, folder):
    # SELECT ফেল করলে SEARCH চালাবে না - এটাই আগের এররের কারণ ছিল
    try:
        typ, _ = mail.select(folder)
        if typ != "OK":
            return 0
        typ2, data = mail.search(None, "ALL")
        if typ2 != "OK":
            return 0
    except Exception:
        return 0
    ids = data[0].split() if data and data[0] else []
    if not ids:
        return 0
    total = 0
    for i in range(0, len(ids), 100):
        batch = ids[i:i+100]
        try:
            mail.store(b",".join(batch), "+FLAGS", "\\Deleted")
            total += len(batch)
        except Exception:
            pass
    try:
        mail.expunge()
    except Exception:
        pass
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
        result["trash_deleted"] = delete_all_in_folder(mail, trash)
        if include_all_mail:
            all_folder = find_all_mail_folder(mail)
            result["all_mail_deleted"] = delete_all_in_folder(mail, all_folder)
            result["trash_deleted"] += delete_all_in_folder(mail, trash)
        return result
    finally:
        try:
            mail.logout()
        except Exception:
            pass


PAGE_TOP = """<!DOCTYPE html>
<html lang="bn"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>LOKI - Gmail Cleaner</title>
<style>
*{box-sizing:border-box}
body{font-family:system-ui,sans-serif;max-width:680px;margin:0 auto;padding:0 16px 40px;line-height:1.6;background:#f6f7f9;color:#1f2430}
.hero{background:linear-gradient(135deg,#141824,#232a3d);color:#fff;border-radius:0 0 20px 20px;padding:36px 24px 28px;margin:0 -16px 20px;text-align:center}
.hero h1{margin:0 0 8px;font-size:34px;letter-spacing:.5px}
.hero h1 .loki{color:#ff5a52}
.hero p{margin:0;color:#c7cdd9}
.chips{margin-top:16px;display:flex;flex-wrap:wrap;gap:8px;justify-content:center}
.chip{background:rgba(255,255,255,.12);border:1px solid rgba(255,255,255,.25);border-radius:999px;padding:4px 14px;font-size:14px}
.steps{display:flex;gap:10px;justify-content:center;margin:18px 0;flex-wrap:wrap}
.step{background:#fff;border:1px solid #e3e6ec;border-radius:12px;padding:8px 14px;font-size:14px}
.step b{display:inline-block;background:#c5221f;color:#fff;border-radius:50%;width:22px;height:22px;line-height:22px;text-align:center;margin-right:6px}
input,button{font-size:16px;padding:12px;width:100%;margin:6px 0;border-radius:10px}
input[type=email],input[type=password],input[name=confirm]{border:1px solid #cfd4de;background:#fff}
input[type=checkbox]{width:22px;height:22px;accent-color:#c5221f;flex:none}
label.folder{display:flex;align-items:center;gap:12px;padding:14px;border:1px solid #e3e6ec;border-radius:12px;margin:8px 0;cursor:pointer;background:#fff;font-weight:600}
label.folder:hover{border-color:#c5221f}
label.field{display:block;font-weight:600;margin-top:12px}
button{background:#c5221f;color:#fff;border:0;cursor:pointer;font-weight:700}
button.safe{background:#188038}
.box{background:#fff;border:1px solid #e3e6ec;border-radius:16px;padding:20px;margin:16px 0;box-shadow:0 2px 10px rgba(20,24,36,.06)}
.warn{background:#fef3c7;border:1px solid #f59e0b;padding:14px;border-radius:12px}
small{color:#5b6270}
a{color:#c5221f;font-weight:600}
</style></head><body>
<div class="hero">
<h1><span class="loki">LOKI</span> - Gmail Cleaner</h1>
<p>নিজের Gmail এক ক্লিকে পরিষ্কার করো। অ্যাপ পাসওয়ার্ড কোথাও সেভ হয় না।</p>
<div class="chips"><span class="chip">Inbox</span><span class="chip">Sent</span><span class="chip">Spam</span><span class="chip">Chats</span><span class="chip">Trash</span></div>
</div>
<div class="steps">
<span class="step"><b>1</b>তথ্য দাও</span>
<span class="step"><b>2</b>ফোল্ডার বেছে নাও</span>
<span class="step"><b>3</b>DELETE লিখে ক্লিন করো</span>
</div>
<div class="warn"><b>সাবধান:</b> এটা স্থায়ীভাবে মুছে ফেলে। একবার মুছে গেলে আর ফেরত আসবে না। আগে দরকারি মেইল ব্যাকআপ নিয়ে নাও।</div>
"""

PAGE_BOTTOM = """
<p><small>LOKI - Gmail Cleaner · শুধু তোমার নিজের Gmail-এর জন্য। App Password কাউকে দেবে না, চ্যাটেও পাঠাবে না।</small></p>
</body></html>
"""

CHECKBOXES_HTML = """
<p><b>যা যা মুছতে চাও, টিক দাও:</b></p>
<label class="folder"><input type="checkbox" name="target_inbox" value="1" checked> Inbox</label>
<label class="folder"><input type="checkbox" name="target_sent" value="1" checked> Sent</label>
<label class="folder"><input type="checkbox" name="target_spam" value="1" checked> Spam</label>
<label class="folder"><input type="checkbox" name="target_chats" value="1" checked> Chats</label>
<label class="folder"><input type="checkbox" name="include_all_mail" value="1"> All Mail-ও স্থায়ীভাবে মুছে ফেলো</label>
"""


def targets_from_form(form):
    t = set()
    if form.get("target_inbox", [""])[0] == "1":
        t.add("inbox")
    if form.get("target_sent", [""])[0] == "1":
        t.add("sent")
    if form.get("target_spam", [""])[0] == "1":
        t.add("spam")
    if form.get("target_chats", [""])[0] == "1":
        t.add("chats")
    return t


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_html(PAGE_TOP + """
<div class="box">
<form method="post" action="/count">
<label class="field">Gmail ঠিকানা</label>
<input name="email" type="email" required placeholder="rafi.xtq@gmail.com">
<label class="field">App Password (16 অক্ষর)</label>
<input name="app_password" type="password" required autocomplete="off" placeholder="xxxx xxxx xxxx xxxx">
""" + CHECKBOXES_HTML + """
<button class="safe" type="submit">কতগুলো মেইল আছে দেখো</button>
</form>
</div>
<p>App Password: Google Account &gt; Security &gt; 2-Step Verification &gt; App passwords &gt; Mail।</p>
<p>Gmail-এ IMAP চালু করো: Gmail Settings &gt; See all settings &gt; Forwarding and POP/IMAP &gt; Enable IMAP।</p>
""" + PAGE_BOTTOM)

    def do_POST(self):
        length = int(self.headers.get("Content-Length", 0))
        body = self.rfile.read(length).decode()
        form = parse_qs(body)
        email = form.get("email", [""])[0].strip()
        app_password = form.get("app_password", [""])[0].strip().replace(" ", "")
        targets = targets_from_form(form)
        include_all = form.get("include_all_mail", [""])[0] == "1"

        if self.path == "/count":
            try:
                c = get_counts(email, app_password)
            except Exception as e:
                self.send_html(PAGE_TOP + f"<p><b>লগইন হয়নি:</b> {html.escape(str(e))}</p><p>App Password ঠিক আছে কিনা, IMAP চালু আছে কিনা দেখো।</p><p><a href='/'>ফিরে যাও</a></p>" + PAGE_BOTTOM)
                return
            # টিকগুলো ধরে রাখার জন্য checked অ্যাট্রিবিউট বানাও
            def chk(name):
                return "checked" if name in targets else ""
            all_chk = "checked" if include_all else ""
            self.send_html(PAGE_TOP + f"""
<div class="box">
<h2>এখন যা আছে</h2>
<p>Inbox: <b>{c['inbox']}</b> টা</p>
<p>Sent ({html.escape(c['sent_folder'])}): <b>{c['sent']}</b> টা</p>
<p>Spam ({html.escape(c['spam_folder'])}): <b>{c['spam']}</b> টা</p>
<p>Chats ({html.escape(c['chats_folder'])}): <b>{c['chats']}</b> টা</p>
<p>Trash ({html.escape(c['trash_folder'])}): <b>{c['trash']}</b> টা</p>
<p>All Mail: <b>{c['all_mail']}</b> টা</p>
</div>
<div class="box">
<form method="post" action="/delete" onsubmit="return confirm('সত্যিই সব মুছে ফেলবে? এটা আর ফেরত আসবে না।');">
<input type="hidden" name="email" value="{html.escape(email)}">
<input type="hidden" name="app_password" value="{html.escape(app_password)}">
<p><b>যা যা মুছতে চাও, টিক দাও:</b></p>
<label class="folder"><input type="checkbox" name="target_inbox" value="1" {chk('inbox')}> Inbox</label>
<label class="folder"><input type="checkbox" name="target_sent" value="1" {chk('sent')}> Sent</label>
<label class="folder"><input type="checkbox" name="target_spam" value="1" {chk('spam')}> Spam</label>
<label class="folder"><input type="checkbox" name="target_chats" value="1" {chk('chats')}> Chats</label>
<label class="folder"><input type="checkbox" name="include_all_mail" value="1" {all_chk}> All Mail-ও স্থায়ীভাবে মুছে ফেলো</label>
<p>মুছে ফেলার জন্য নিচে <b>DELETE</b> লিখো:</p>
<input name="confirm" required placeholder="DELETE">
<button type="submit">সবকিছু একসাথে ক্লিন করো</button>
</form>
<p><small> Trash সবসময় শেষে স্থায়ীভাবে খালি হবে।</small></p>
</div>
<p><a href='/'>ফিরে যাও</a></p>
""" + PAGE_BOTTOM)
            return

        if self.path == "/delete":
            confirm = form.get("confirm", [""])[0].strip()
            if confirm != "DELETE":
                self.send_html(PAGE_TOP + "<p>DELETE লেখোনি, তাই কিছু মুছিনি।</p><p><a href='/'>ফিরে যাও</a></p>" + PAGE_BOTTOM)
                return
            if not targets and not include_all:
                self.send_html(PAGE_TOP + "<p>কিছু টিক দাওনি, তাই কিছু মুছিনি।</p><p><a href='/'>ফিরে যাও</a></p>" + PAGE_BOTTOM)
                return
            try:
                r = clean_all(email, app_password, targets=targets, include_all_mail=include_all)
            except Exception as e:
                self.send_html(PAGE_TOP + f"<p><b>মোছা যায়নি:</b> {html.escape(str(e))}</p><p><a href='/'>ফিরে যাও</a></p>" + PAGE_BOTTOM)
                return
            self.send_html(PAGE_TOP + f"""
<div class="box">
<h2>হয়ে গেছে</h2>
<p>Inbox থেকে মুছেছে: <b>{r['inbox_deleted']}</b> টা</p>
<p>Sent থেকে মুছেছে: <b>{r['sent_deleted']}</b> টা</p>
<p>Spam থেকে মুছেছে: <b>{r['spam_deleted']}</b> টা</p>
<p>Chats থেকে মুছেছে: <b>{r['chats_deleted']}</b> টা</p>
<p>Trash থেকে স্থায়ীভাবে মুছেছে: <b>{r['trash_deleted']}</b> টা</p>
<p>All Mail থেকে মুছেছে: <b>{r['all_mail_deleted']}</b> টা</p>
<p>Gmail-এ গিয়ে একবার চেক করে নাও।</p>
</div>
<p><a href='/'>ফিরে যাও</a></p>
""" + PAGE_BOTTOM)
            return

        self.send_html(PAGE_TOP + "<p>ঠিকানা চিনতে পারিনি।</p>" + PAGE_BOTTOM)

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
    HTTPServer((HOST, PORT), Handler).serve_forever()
