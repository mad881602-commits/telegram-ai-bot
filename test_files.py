"""End-to-end test of the files library inside the main bot.

Fake Telegram Bot API + the real handlers: menus, admin upload, storing the
index as a pinned document, sending the PDF, and rebuilding the index after a
restart.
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
    "messages": [],
    "documents": [],   # (document_param, caption, bytes)
    "files": {},
    "pinned": None,
    "counter": 0,
}


def next_id():
    STATE["counter"] += 1
    return STATE["counter"]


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
            STATE["messages"].append(params.get("text", ""))
            return self._send(
                {
                    "message_id": next_id(),
                    "date": 1_700_000_000,
                    "chat": {"id": int(params.get("chat_id", 0) or 0), "type": "private"},
                    "text": params.get("text", ""),
                }
            )

        if method == "sendDocument":
            fid = f"FID{next_id()}"
            path = f"docs/{fid}"
            if file_bytes is not None:
                STATE["files"][path] = file_bytes
            STATE["documents"].append((params.get("document", fid), params.get("caption", ""), file_bytes))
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
        await asyncio.sleep(0.5)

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

    # /files opens the menu
    await send(msg(1, text="/files"))
    if "اختار القسم" not in STATE["messages"][-1]:
        print("FAIL: /files did not open the menu:", STATE["messages"][-1:])
        return 1

    # branch -> subject with nothing stored
    await send(cb(2, "F:b:lectures"))
    if "اختار المادة" not in STATE["messages"][-1]:
        print("FAIL: branch menu missing:", STATE["messages"][-1:])
        return 1
    await send(cb(3, "F:s:lectures:zoo"))
    if "مفيش ملفات" not in STATE["messages"][-1]:
        print("FAIL: empty subject not reported:", STATE["messages"][-1:])
        return 1

    # a non-admin cannot upload
    await send(msg(4, document="STRANGER", user=777))
    if sb.pending.get(777):
        print("FAIL: a stranger was allowed to upload")
        return 1

    # admin upload -> branch -> subject -> number
    await send(msg(5, document="REALFILEID_ABC"))
    if not sb.pending.get(555):
        print("FAIL: admin upload was not accepted")
        return 1
    await send(cb(6, "F:u:lectures"))
    await send(cb(7, "F:us:lectures:zoo"))
    await send(cb(8, "F:un:lectures:zoo:3"))

    stored = sb.index.get("lectures", "zoo", "3")
    if not stored or stored["fid"] != "REALFILEID_ABC":
        print("FAIL: item not stored:", stored)
        return 1

    labels = [button.text for row in sb.kb_items("lectures", "zoo").inline_keyboard for button in row]
    if "ملف 3" not in labels:
        print("FAIL: legacy item without a custom title lost its fallback label:", labels)
        return 1
    sb.index.put("lectures", "zoo", "3", "REALFILEID_ABC", "نبات محاضرة 3.pdf", title="المحاضرة الثالثة")
    sb.index.put("lectures", "zoo", "3", "REALFILEID_ABC", "نبات محاضرة 3.pdf")
    labels = [button.text for row in sb.kb_items("lectures", "zoo").inline_keyboard for button in row]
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

    # the subject now lists the file, and pressing it sends the PDF
    await send(cb(9, "F:s:lectures:zoo"))
    await send(cb(10, "F:f:lectures:zoo:3"))
    if not [d for d in STATE["documents"] if d[0] == "REALFILEID_ABC"]:
        print("FAIL: pressing the item did not send the stored file")
        return 1

    # restart: a fresh index must rebuild itself from the pinned document
    sb.index = sb.TelegramIndex(app.bot)
    await sb.index.load()
    restored = sb.index.get("lectures", "zoo", "3")
    if not restored or restored["fid"] != "REALFILEID_ABC":
        print("FAIL: index not restored after restart:", restored)
        return 1

    await app.shutdown()
    print("PASS: menus, admin upload, file delivery and restart recovery all work")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
