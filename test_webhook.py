"""Webhook-mode test: the same update delivered twice must produce one reply.

Telegram re-delivers an update when the answer is slow (free instance booting),
so this checks the duplicate guard while the real handlers run.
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

STATE = {"send_message": []}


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
            return self._ok({"id": 42, "is_bot": True, "first_name": "T", "username": "t"})
        if method == "sendMessage":
            STATE["send_message"].append(params.get("text", ""))
            return self._ok(
                {
                    "message_id": 1,
                    "date": 1_700_000_000,
                    "chat": {"id": int(params.get("chat_id", 0)), "type": "private"},
                    "text": params.get("text", ""),
                }
            )
        return self._ok(True)

    def log_message(self, *args):
        pass


def serve() -> str:
    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return f"http://127.0.0.1:{server.server_address[1]}/bot"


async def run() -> int:
    base = serve()
    import bot as botmod
    from telegram import Update
    from telegram.ext import CommandHandler, MessageHandler, filters

    app = (
        botmod.Application.builder()
        .token(os.environ["TELEGRAM_TOKEN"])
        .base_url(base)
        .base_file_url(base)
        .updater(None)  # webhook style: no polling
        .build()
    )
    app.add_handler(CommandHandler("start", botmod.on_start))
    app.add_handler(CommandHandler("reset", botmod.on_reset))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, botmod.on_text))
    app.add_error_handler(botmod.on_error)
    await app.initialize()

    update = Update.de_json(
        {
            "update_id": 7001,
            "message": {
                "message_id": 1,
                "date": 1_700_000_000,
                "chat": {"id": 555, "type": "private", "first_name": "Hossam"},
                "from": {"id": 555, "is_bot": False, "first_name": "Hossam"},
                "text": "ازيك عامل ايه",
            },
        },
        app.bot,
    )

    await app.process_update(update)          # first delivery
    await asyncio.sleep(1)
    await app.process_update(update)          # Telegram retry of the same update
    await asyncio.sleep(3)
    await app.shutdown()

    replies = STATE["send_message"]
    print("replies:", len(replies))
    for r in replies:
        print(" ->", r[:120])
    if len(replies) != 1:
        print("FAIL: expected exactly one reply for a duplicated update")
        return 1
    print("PASS: duplicate update answered once")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(run()))
