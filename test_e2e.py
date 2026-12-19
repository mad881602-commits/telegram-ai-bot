"""End-to-end test: fake Telegram Bot API + the real Gemini call.

Proves the whole pipeline without touching real Telegram:
  message in -> history kept -> Gemini answer -> sendMessage out.

Run:  python3 test_e2e.py
"""

import asyncio
import json
import os
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs

os.environ.setdefault("TELEGRAM_TOKEN", "123456:TESTTOKEN")
os.environ.setdefault("GEMINI_API_KEY_FILE", "/tmp/gk")

STATE = {"send_message": [], "send_action": 0, "updates_served": 0}


def make_update(update_id: int, text: str) -> dict:
    return {
        "update_id": update_id,
        "message": {
            "message_id": update_id,
            "date": 1_700_000_000,
            "chat": {"id": 555, "type": "private", "first_name": "Hossam"},
            "from": {"id": 555, "is_bot": False, "first_name": "Hossam"},
            "text": text,
        },
    }


UPDATES = [make_update(1, "اسمي حسام وانا من اسكندرية"), make_update(2, "اسمي ايه ومنين؟")]


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def _ok(self, result):
        body = json.dumps({"ok": True, "result": result}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _params(self):
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length).decode() if length else ""
        if self.headers.get("Content-Type", "").startswith("application/json"):
            try:
                return json.loads(raw or "{}")
            except json.JSONDecodeError:
                return {}
        return {k: v[0] for k, v in parse_qs(raw).items()}

    def do_POST(self):
        method = self.path.rsplit("/", 1)[-1]
        params = self._params()
        if method == "getMe":
            return self._ok(
                {"id": 42, "is_bot": True, "first_name": "Test", "username": "testbot"}
            )
        if method == "getUpdates":
            served = STATE["updates_served"]
            if served < len(UPDATES):
                STATE["updates_served"] = served + 1
                return self._ok([UPDATES[served]])
            return self._ok([])
        if method == "sendMessage":
            STATE["send_message"].append(params.get("text", ""))
            return self._ok(
                {
                    "message_id": 100 + len(STATE["send_message"]),
                    "date": 1_700_000_000,
                    "chat": {"id": int(params.get("chat_id", 0)), "type": "private"},
                    "text": params.get("text", ""),
                }
            )
        if method == "sendChatAction":
            STATE["send_action"] += 1
            return self._ok(True)
        return self._ok(True)

    def do_GET(self):
        return self.do_POST()

    def log_message(self, *args):
        pass


def serve() -> str:
    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    port = server.server_address[1]
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return f"http://127.0.0.1:{port}/bot"


async def run() -> int:
    base = serve()
    import bot as botmod

    app = (
        botmod.Application.builder()
        .token(os.environ["TELEGRAM_TOKEN"])
        .base_url(base)
        .base_file_url(base)
        .build()
    )
    from telegram.ext import CommandHandler, MessageHandler, filters

    app.add_handler(CommandHandler("start", botmod.on_start))
    app.add_handler(CommandHandler("reset", botmod.on_reset))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, botmod.on_text))
    app.add_error_handler(botmod.on_error)

    await app.initialize()
    await app.start()
    await app.updater.start_polling(drop_pending_updates=False)

    for _ in range(120):
        if len(STATE["send_message"]) >= 2:
            break
        await asyncio.sleep(1)

    await app.updater.stop()
    await app.stop()
    await app.shutdown()

    replies = STATE["send_message"]
    print("typing actions sent:", STATE["send_action"])
    for i, r in enumerate(replies, 1):
        print(f"reply {i}: {r!r}")
    if len(replies) < 2:
        print("FAIL: expected two replies")
        return 1
    if "حسام" not in replies[1]:
        print("FAIL: second reply lost the name from the earlier message (no context)")
        return 1
    print("PASS: bot replied twice and remembered the earlier message")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(run()))
