"""End-to-end test of the study-files library with the FIXED keyboard.

Fake Telegram Bot API + the real handlers: the main keyboard under the chat,
subject -> محاضرات/سكاشن -> file name -> the PDF, the admin upload flow, the AI
fallback for ordinary text, the keyboard-size rules and restart recovery.
"""

import asyncio
import json
import os
import re
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs

os.environ.setdefault("TELEGRAM_TOKEN", "123456:TESTTOKEN")
os.environ.setdefault("ADMIN_USER_IDS", "555")
os.environ.setdefault("OWNER_CHAT_ID", "555")

STATE = {
    "messages": [],     # {"text": ..., "keyboard": [[...]] or None}
    "documents": [],    # (document_param, caption, bytes, keyboard)
    "files": {},
    "pinned": None,
    "counter": 0,
}


def next_id():
    STATE["counter"] += 1
    return STATE["counter"]


def parse_markup(raw):
    if raw in (None, ""):
        return None
    if isinstance(raw, dict):
        markup = raw
    else:
        try:
            markup = json.loads(raw)
        except (TypeError, ValueError):
            return None
    keyboard = markup.get("keyboard")
    if not keyboard:
        return None
    return [[b if isinstance(b, str) else b.get("text", "") for b in row] for row in keyboard]


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def _send(self, payload, raw=None, ctype="application/json"):
        body = raw if raw is not None else json.dumps({"ok": True, "result": payload}).encode()
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        m = re.match(r"^/file/bot[^/]+/(.+)$", self.path)
        if m:
            data = STATE["files"].get(m.group(1))
            if data is None:
                self.send_response(404)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            self._send(None, raw=data, ctype="application/octet-stream")
            return
        self._send(True)

    def do_POST(self):
        method = self.path.rsplit("/", 1)[-1]
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length) if length else b""
        ctype = self.headers.get("Content-Type", "")
        params, file_bytes = {}, None
        if ctype.startswith("application/json"):
            try:
                params = json.loads(body or b"{}")
            except json.JSONDecodeError:
                params = {}
        elif "multipart/form-data" in ctype:
            boundary = ctype.split("boundary=")[1].encode()
            for part in body.split(b"--" + boundary):
                if b"\r\n\r\n" not in part:
                    continue
                head, value = part.split(b"\r\n\r\n", 1)
                value = value.rstrip(b"\r\n--")
                name = re.search(rb'name="([^"]+)"', head)
                if not name:
                    continue
                if b"filename=" in head:
                    file_bytes = value
                else:
                    params[name.group(1).decode()] = value.decode("utf-8", "replace")
        else:
            params = {k: v[0] for k, v in parse_qs(body.decode()).items()}

        if method == "getMe":
            return self._send({"id": 42, "is_bot": True, "first_name": "T", "username": "t"})

        if method in ("sendMessage", "editMessageText"):
            text = params.get("text", "")
            STATE["messages"].append(
                {"text": text, "keyboard": parse_markup(params.get("reply_markup"))}
            )
            return self._send(
                {
                    "message_id": next_id(),
                    "date": 1_700_000_000,
                    "chat": {"id": int(params.get("chat_id", 0) or 0), "type": "private"},
                    "text": text,
                }
            )

        if method == "sendDocument":
            fid = f"FID{next_id()}"
            path = f"docs/{fid}"
            if file_bytes is not None:
                STATE["files"][path] = file_bytes
            STATE["documents"].append(
                (
                    params.get("document", fid),
                    params.get("caption", ""),
                    file_bytes,
                    parse_markup(params.get("reply_markup")),
                )
            )
            return self._send(
                {
                    "message_id": next_id(),
                    "date": 1_700_000_000,
                    "chat": {"id": int(params.get("chat_id", 0) or 0), "type": "private"},
                    "document": {
                        "file_id": fid,
                        "file_unique_id": "u" + fid,
                        "file_name": params.get("document", "file"),
                        "file_path": path,
                    },
                }
            )

        if method == "getChat":
            msg = STATE["pinned"]
            payload = {
                "id": int(params.get("chat_id", 0) or 0),
                "type": "private",
                "accent_color_id": 0,
                "max_reaction_count": 11,
            }
            if msg:
                payload["pinned_message"] = msg
            return self._send(payload)

        if method == "getFile":
            fid = params.get("file_id", "")
            return self._send({"file_id": fid, "file_unique_id": "u" + fid, "file_path": f"docs/{fid}"})

        return self._send(True)

    def log_message(self, *args):
        pass


def serve() -> str:
    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return f"http://127.0.0.1:{server.server_address[1]}/bot"


def check_keyboard(keyboard, where):
    """Every fixed keyboard: 2-3 buttons a row, at most 20 buttons, home button."""
    if not keyboard:
        raise AssertionError(f"{where}: no reply keyboard was sent")
    flat = [b for row in keyboard for b in row]
    if len(flat) > 20:
        raise AssertionError(f"{where}: {len(flat)} buttons (max 20): {keyboard}")
    for row in keyboard:
        if not 2 <= len(row) <= 3:
            raise AssertionError(f"{where}: row with {len(row)} buttons: {row}")
    if not any(label == "القائمة الرئيسية" or label.endswith(" القائمة الرئيسية") for label in flat):
        raise AssertionError(f"{where}: no القائمة الرئيسية button: {keyboard}")
    return flat


async def main() -> int:
    base = serve()
    import bot as sb
    from telegram import Update
    from telegram.ext import (
        CallbackQueryHandler,
        CommandHandler,
        MessageHandler,
        filters,
    )

    app = (
        sb.Application.builder()
        .token(os.environ["TELEGRAM_TOKEN"])
        .base_url(base)
        .base_file_url(base.replace("/bot", "/file/bot"))
        .updater(None)
        .build()
    )
    app.add_handler(CommandHandler("start", sb.on_start))
    app.add_handler(CommandHandler("files", sb.on_files))
    app.add_handler(CallbackQueryHandler(sb.on_callback))
    app.add_handler(MessageHandler(filters.Document.ALL, sb.on_document))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, sb.on_text))
    app.add_error_handler(sb.on_error)

    await app.initialize()
    sb.index = sb.TelegramIndex(app.bot)
    await sb.index.load()

    async def send(update_json):
        await app.process_update(Update.de_json(update_json, app.bot))
        await asyncio.sleep(0.01)

    def msg(uid, text=None, document=None, user=555):
        m = {
            "message_id": uid,
            "date": 1_700_000_000,
            "chat": {"id": user, "type": "private", "first_name": "Hossam"},
            "from": {"id": user, "is_bot": False, "first_name": "Hossam"},
        }
        if text:
            m["text"] = text
            if text.startswith("/"):
                m["entities"] = [
                    {"type": "bot_command", "offset": 0, "length": len(text.split()[0])}
                ]
        if document:
            m["document"] = {
                "file_id": document,
                "file_unique_id": "u" + document,
                "file_name": "نبات محاضرة 3.pdf",
                "mime_type": "application/pdf",
            }
        return {"update_id": uid, "message": m}

    def cb(uid, data, user=555):
        return {
            "update_id": uid,
            "callback_query": {
                "id": str(uid),
                "from": {"id": user, "is_bot": False, "first_name": "Hossam"},
                "chat_instance": "ci",
                "data": data,
                "message": {
                    "message_id": uid,
                    "date": 1_700_000_000,
                    "chat": {"id": user, "type": "private"},
                    "text": "menu",
                },
            },
        }

    def last():
        return STATE["messages"][-1]

    # /start and /files both open the fixed keyboard
    for uid, command in ((1, "/start"), (2, "/files")):
        await send(msg(uid, text=command))
        flat = check_keyboard(last()["keyboard"], command)
        if sb.subject_button_label("zoo") not in flat:
            print(f"FAIL: {command} keyboard has no subject buttons:", flat)
            return 1

    # subject -> محاضرات/سكاشن
    await send(msg(3, text="علم حيوان"))
    flat = check_keyboard(last()["keyboard"], "subject")
    if sb.branch_button_label("lectures") not in flat or sb.branch_button_label("sections") not in flat:
        print("FAIL: subject did not offer محاضرات/سكاشن:", flat)
        return 1

    # branch with nothing stored yet
    await send(msg(4, text="محاضرات"))
    if "مفيش ملفات" not in last()["text"]:
        print("FAIL: empty branch not reported:", last())
        return 1
    check_keyboard(last()["keyboard"], "empty branch")

    # a non-admin cannot upload
    await send(msg(5, document="STRANGER", user=777))
    if sb.pending.get(777):
        print("FAIL: a stranger was allowed to upload")
        return 1

    # admin upload -> branch -> subject -> number (inline flow stays for uploads)
    await send(msg(6, document="REALFILEID_ABC"))
    if not sb.pending.get(555):
        print("FAIL: admin upload was not accepted")
        return 1
    await send(cb(7, "F:u:lectures"))
    await send(cb(8, "F:us:lectures:zoo"))
    await send(cb(9, "F:un:lectures:zoo:3"))

    stored = sb.index.get("lectures", "zoo", "3")
    if not stored or stored["fid"] != "REALFILEID_ABC":
        print("FAIL: item not stored:", stored)
        return 1

    # a file without a custom title keeps the "ملف N" fallback
    labels = [label for _, label in sb.item_entries("lectures", "zoo")]
    if "ملف 3" not in labels:
        print("FAIL: legacy item without a title lost its fallback label:", labels)
        return 1
    sb.index.put("lectures", "zoo", "3", "REALFILEID_ABC", "نبات محاضرة 3.pdf", title="المحاضرة الثالثة")
    sb.index.put("lectures", "zoo", "3", "REALFILEID_ABC", "نبات محاضرة 3.pdf")
    labels = [label for _, label in sb.item_entries("lectures", "zoo")]
    if "المحاضرة الثالثة" not in labels or "ملف 3" in labels:
        print("FAIL: custom title is not shown or was lost on update:", labels)
        return 1

    index_docs = [d for d in STATE["documents"] if d[1].startswith("فهرس")]
    if not index_docs:
        print("FAIL: the index document was never uploaded")
        return 1

    # the pinned document now holds the index -> simulate Telegram
    STATE["pinned"] = {
        "message_id": 999,
        "date": 1_700_000_000,
        "chat": {"id": 555, "type": "private"},
        "document": {
            "file_id": "FIDINDEX",
            "file_unique_id": "uFIDINDEX",
            "file_name": "study-index.json",
            "file_path": "docs/FIDINDEX",
        },
    }
    STATE["files"]["docs/FIDINDEX"] = index_docs[-1][2]

    # the fixed keyboard now walks subject -> branch -> file -> PDF
    await send(msg(10, text="علم حيوان"))
    await send(msg(11, text="محاضرات"))
    flat = check_keyboard(last()["keyboard"], "files")
    if sb.item_button_label("المحاضرة الثالثة") not in flat:
        print("FAIL: the file title is not on the keyboard:", flat)
        return 1
    await send(msg(12, text=sb.item_button_label("المحاضرة الثالثة")))
    sent = [d for d in STATE["documents"] if d[0] == "REALFILEID_ABC"]
    if not sent:
        print("FAIL: tapping the file name did not send the stored PDF")
        return 1
    check_keyboard(sent[-1][3], "after the PDF")
    if "المحاضرة الثالثة" not in sent[-1][1]:
        print("FAIL: PDF caption lost the file name:", sent[-1][1])
        return 1

    # رجوع goes back one step, القائمة الرئيسية goes home
    await send(msg(13, text="رجوع"))
    flat = check_keyboard(last()["keyboard"], "back")
    if sb.branch_button_label("lectures") not in flat or sb.item_button_label("المحاضرة الثالثة") in flat:
        print("FAIL: رجوع did not go back to the محاضرات/سكاشن step:", flat)
        return 1
    await send(msg(14, text=sb.HOME_BUTTON_LABEL))
    flat = check_keyboard(last()["keyboard"], "home")
    if sb.subject_button_label("zoo") not in flat:
        print("FAIL: القائمة الرئيسية did not return to the subject list:", flat)
        return 1

    # Exercise every generated file button against a fixture with 57 entries.
    # The file IDs and original titles in the index must remain untouched.
    sb.index.data["items"] = {}
    combos = [(branch, subject) for branch in sb.BRANCHES for subject, _ in sb.SUBJECTS]
    fixture = []
    for number in range(1, 58):
        branch, subject = ("lectures", "zoo") if number <= 17 else combos[(number - 18) % len(combos)]
        title = f"اختبار ملف {number}"
        file_id = f"FIXTURE_FILE_{number}"
        sb.index.put(branch, subject, str(number), file_id, f"original-{number}.pdf", title=title)
        fixture.append((branch, subject, str(number), file_id, title))

    index_snapshot = json.dumps(sb.index.data, ensure_ascii=False, sort_keys=True)
    await send(msg(100, text="/files"))
    flat = check_keyboard(last()["keyboard"], "57-file main menu")
    for subject_key, _ in sb.SUBJECTS:
        if sb.subject_button_label(subject_key) not in flat:
            print("FAIL: missing emoji subject button:", subject_key, flat)
            return 1

    # The direct-branch fallback also renders and resolves emoji subject labels.
    sb.nav.pop(555, None)
    await send(msg(101, text=sb.branch_button_label("sections")))
    flat = check_keyboard(last()["keyboard"], "branch-to-subject fallback")
    if sb.subject_button_label("botany") not in flat:
        print("FAIL: branch fallback did not show an emoji subject button:", flat)
        return 1
    await send(msg(102, text=sb.subject_button_label("botany")))
    if sb.branch_button_label("sections") not in [label for row in last()["keyboard"] for label in row]:
        print("FAIL: emoji subject button did not resolve to its branch menu")
        return 1
    sb.nav.pop(555, None)
    await send(msg(103, text=sb.item_button_label("اختبار ملف 1")))
    if not any(doc[0] == "FIXTURE_FILE_1" for doc in STATE["documents"]):
        print("FAIL: emoji file label did not resolve after navigation state was cleared")
        return 1

    uid = 200
    for branch, subject, number, file_id, title in fixture:
        # Select the correct subject and branch using the exact emoji button text.
        await send(msg(uid, text=sb.subject_button_label(subject)))
        uid += 1
        branch_keyboard = check_keyboard(last()["keyboard"], "subject branch menu")
        if sb.branch_button_label(branch) not in branch_keyboard:
            print("FAIL: subject mapped to wrong branch menu:", subject, branch_keyboard)
            return 1
        await send(msg(uid, text=sb.branch_button_label(branch)))
        uid += 1
        entries = sb.item_entries(branch, subject)
        pages = max(1, (len(entries) + sb.ITEMS_PER_PAGE - 1) // sb.ITEMS_PER_PAGE)
        target_page = next(i for i, entry in enumerate(entries) if entry[0] == number) // sb.ITEMS_PER_PAGE
        for page in range(pages):
            flat = check_keyboard(last()["keyboard"], "file keyboard")
            if page != target_page:
                if page < target_page:
                    await send(msg(uid, text=sb.NEXT_BUTTON_LABEL))
                else:
                    await send(msg(uid, text=sb.PREV_BUTTON_LABEL))
                uid += 1
                flat = check_keyboard(last()["keyboard"], "paged file keyboard")
            if page == target_page:
                label = sb.item_button_label(title)
                if label not in flat:
                    print("FAIL: missing file button:", label, flat)
                    return 1
                await send(msg(uid, text=label))
                uid += 1
                if not any(doc[0] == file_id for doc in STATE["documents"]):
                    print("FAIL: emoji file button sent the wrong file ID:", title, file_id)
                    return 1
                check_keyboard(last()["keyboard"], "keyboard after file delivery")
        # Reset state before the next fixture item by returning through the home button.
        await send(msg(uid, text=sb.HOME_BUTTON_LABEL))
        uid += 1

    if json.dumps(sb.index.data, ensure_ascii=False, sort_keys=True) != index_snapshot:
        print("FAIL: display/navigation changed the index data")
        return 1

    # ordinary text still goes to the AI (no key in tests -> setup hint)
    before = len(STATE["messages"])
    await send(msg(15, text="ازيك يا بوت"))
    if len(STATE["messages"]) == before:
        print("FAIL: plain chat got no answer")
        return 1
    if sb.HOME_BUTTON_LABEL in (last()["keyboard"] or []):
        print("FAIL: a chat answer replaced the keyboard")
        return 1

    # restart: a fresh index must rebuild itself from the pinned document
    sb.index = sb.TelegramIndex(app.bot)
    await sb.index.load()
    restored = sb.index.get("lectures", "zoo", "3")
    if not restored or restored["fid"] != "REALFILEID_ABC":
        print("FAIL: index not restored after restart:", restored)
        return 1

    await app.shutdown()
    print("PASS: fixed keyboard menus, admin upload, file delivery, AI fallback and restart recovery all work")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
