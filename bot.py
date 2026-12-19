"""Telegram chat bot — Egyptian Arabic AI assistant on a zero budget.

Runtime env vars:
  TELEGRAM_TOKEN   BotFather token (required)
  GEMINI_API_KEY   Google AI Studio API key (required unless GEMINI_API_KEY_FILE is set)
  GEMINI_API_KEY_FILE  path to a file holding the key (alternative to GEMINI_API_KEY)
  GEMINI_MODELS    comma separated model fallback chain
  BOT_NAME         display name used in the system prompt
  ALLOWED_USER_IDS comma separated Telegram user ids allowed to talk to the bot (empty = everyone)
  WEBHOOK_URL      public https base url; when set the bot runs in webhook mode, else long polling
  PORT             port for the health server / webhook (default 8080)
  HISTORY_TURNS    how many past messages per chat to keep as context (default 12)
"""

import asyncio
import logging
import os
from collections import defaultdict, deque

import httpx
from telegram import Update
from telegram.constants import ChatAction
from telegram.ext import (
    Application,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

logging.basicConfig(
    format="%(asctime)s %(levelname)s %(name)s | %(message)s", level=logging.INFO
)
log = logging.getLogger("tgbot")

TELEGRAM_TOKEN = os.environ.get("TELEGRAM_TOKEN", "").strip()
BOT_NAME = os.environ.get("BOT_NAME", "المساعد").strip() or "المساعد"
MODELS = [
    m.strip()
    for m in os.environ.get(
        "GEMINI_MODELS",
        "gemini-helium,gemini-3.8-flash,gemini-3.6-flash,gemini-3.5-flash-lite",
    ).split(",")
    if m.strip()
]
ALLOWED = {
    int(x) for x in os.environ.get("ALLOWED_USER_IDS", "").replace(" ", "").split(",") if x
}
HISTORY_TURNS = int(os.environ.get("HISTORY_TURNS", "12"))
PORT = int(os.environ.get("PORT", "8080"))
WEBHOOK_URL = os.environ.get("WEBHOOK_URL", "").strip().rstrip("/")
API_BASE = os.environ.get(
    "GEMINI_API_BASE", "https://generativelanguage.googleapis.com/v1beta"
)

SYSTEM_PROMPT = f"""انت {BOT_NAME}، مساعد ذكي بتكلم المستخدم بالعامية المصرية.
- ردودك قصيرة وطبيعية زي ما الأصحاب بيتكلموا، من غير فصحى ولا كلام رسمي.
- فاهم سياق المحادثة اللي فاتت واستخدمه (لو المستخدم قال "هو" أو "ده" اعرف هو بيقصد ايه).
- لو مش متأكد من حاجة قول مش متأكد، وما تخترعش معلومات ولا أرقام.
- ما تقولش انك موديل أو شركة، انت بس مساعد المستخدم.
- الإيموجي خفيف جدًا، ومن غير مقدمات طويلة."""


def read_api_key() -> str:
    key = os.environ.get("GEMINI_API_KEY", "").strip()
    if key:
        return key
    path = os.environ.get("GEMINI_API_KEY_FILE", "").strip()
    if path and os.path.exists(path):
        with open(path, "r", encoding="utf-8") as fh:
            return fh.read().strip()
    return ""


GEMINI_API_KEY = read_api_key()

history: dict[int, deque] = defaultdict(lambda: deque(maxlen=HISTORY_TURNS))
chat_locks: dict[int, asyncio.Lock] = defaultdict(asyncio.Lock)

_seen_ids: deque = deque(maxlen=1000)
_seen_set: set = set()


def already_handled(update: Update) -> bool:
    """Telegram re-delivers an update when the reply is slow (e.g. the free
    instance was asleep and is still booting). Answer each update id once."""
    uid = getattr(update, "update_id", None)
    if uid is None:
        return False
    if uid in _seen_set:
        log.info("duplicate update %s ignored", uid)
        return True
    if len(_seen_ids) == _seen_ids.maxlen:
        _seen_set.discard(_seen_ids[0])
    _seen_ids.append(uid)
    _seen_set.add(uid)
    return False

_client: httpx.AsyncClient | None = None


def client() -> httpx.AsyncClient:
    global _client
    if _client is None:
        _client = httpx.AsyncClient(timeout=httpx.Timeout(60.0, connect=10.0))
    return _client


def extract_text(payload: dict) -> str:
    try:
        parts = payload["candidates"][0]["content"]["parts"]
    except (KeyError, IndexError):
        return ""
    return "".join(p.get("text", "") for p in parts if isinstance(p, dict)).strip()


async def ask_gemini(chat_id: int, user_text: str) -> str:
    """Send the chat history to Gemini, trying each model until one answers."""
    if not GEMINI_API_KEY:
        return "مش متظبط عندي مفتاح الذكاء الاصطناعي، قول لصاحب البوت يظبطه."

    contents = [{"role": "user", "parts": [{"text": SYSTEM_PROMPT}]}]
    contents.append(
        {"role": "model", "parts": [{"text": "تمام، أنا جاهز. قول لي عايز إيه."}]}
    )
    for item in history[chat_id]:
        contents.append(item)
    contents.append({"role": "user", "parts": [{"text": user_text}]})

    body = {
        "contents": contents,
        "generationConfig": {"temperature": 0.8, "maxOutputTokens": 1200},
    }
    headers = {"Content-Type": "application/json", "x-goog-api-key": GEMINI_API_KEY}

    last_error = ""
    for model in MODELS:
        url = f"{API_BASE}/models/{model}:generateContent"
        try:
            resp = await client().post(url, headers=headers, json=body)
        except httpx.HTTPError as exc:
            last_error = f"{model}: {type(exc).__name__}"
            log.warning("model %s network error: %s", model, exc)
            continue

        if resp.status_code == 200:
            text = extract_text(resp.json())
            if text:
                return text
            last_error = f"{model}: empty answer"
            continue

        last_error = f"{model}: HTTP {resp.status_code}"
        log.warning("model %s HTTP %s: %s", model, resp.status_code, resp.text[:200])
        if resp.status_code in (400, 401, 403, 404):
            continue
        # 429 / 5xx: try the next model right away
        continue

    log.error("all models failed, last error: %s", last_error)
    return "معلش، دماغي اتلخبطت دلوقتي. جرّب تبعت تاني بعد شوية."


def chunk(text: str, size: int = 4000) -> list[str]:
    text = text.strip()
    if not text:
        return []
    out, buf = [], ""
    for line in text.splitlines(keepends=True):
        while len(line) > size:
            if buf:
                out.append(buf)
                buf = ""
            out.append(line[:size])
            line = line[size:]
        if len(buf) + len(line) > size:
            out.append(buf)
            buf = ""
        buf += line
    if buf.strip():
        out.append(buf)
    return out or [text[:size]]


def allowed(update: Update) -> bool:
    if not ALLOWED:
        return True
    user = update.effective_user
    return bool(user and user.id in ALLOWED)


async def on_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if already_handled(update):
        return
    if not allowed(update):
        return
    await update.message.reply_text(
        f"أهلًا! أنا {BOT_NAME} 🤖\n"
        "اتكلم معايا بأي حاجة، وأنا فاكر اللي قلته قبل كده في نفس المحادثة.\n"
        "لو عايز تبدأ من الأول ابعت /reset"
    )


async def on_reset(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if already_handled(update):
        return
    if not allowed(update):
        return
    history.pop(update.effective_chat.id, None)
    await update.message.reply_text("مسحت اللي فات، نبدأ من جديد 👍")


async def on_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if already_handled(update):
        return
    if not update.message or not update.message.text:
        return
    if not allowed(update):
        await update.message.reply_text("البوت ده خاص، مش مسموح لك تستخدمه.")
        return

    chat_id = update.effective_chat.id
    user_text = update.message.text.strip()[:4000]
    if not user_text:
        return

    async with chat_locks[chat_id]:
        try:
            await context.bot.send_chat_action(chat_id=chat_id, action=ChatAction.TYPING)
        except Exception:  # typing is cosmetic
            pass

        answer = await ask_gemini(chat_id, user_text)
        history[chat_id].append({"role": "user", "parts": [{"text": user_text}]})
        history[chat_id].append({"role": "model", "parts": [{"text": answer}]})

        for piece in chunk(answer):
            await update.message.reply_text(piece)


async def on_other(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if already_handled(update):
        return
    if update.message and allowed(update):
        await update.message.reply_text(
            "أنا بفهم الكلام المكتوب بس دلوقتي. اكتب لي اللي عايزه 🙏"
        )


async def on_error(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
    log.exception("handler error", exc_info=context.error)


async def health_server() -> None:
    """Tiny HTTP server so free hosts see an open port and keep the service alive."""

    async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            await asyncio.wait_for(reader.read(1024), timeout=5)
        except Exception:
            pass
        body = b"ok"
        writer.write(
            b"HTTP/1.1 200 OK\r\nContent-Type: text/plain\r\nContent-Length: "
            + str(len(body)).encode()
            + b"\r\nConnection: close\r\n\r\n"
            + body
        )
        try:
            await writer.drain()
        except Exception:
            pass
        writer.close()

    server = await asyncio.start_server(handle, "0.0.0.0", PORT)
    log.info("health server listening on %s", PORT)
    async with server:
        await server.serve_forever()


async def start_health(context: ContextTypes.DEFAULT_TYPE) -> None:
    if WEBHOOK_URL:
        # in webhook mode python-telegram-bot runs its own HTTP server on PORT
        return
    asyncio.create_task(health_server())


def build_app() -> Application:
    app = (
        Application.builder()
        .token(TELEGRAM_TOKEN)
        .post_init(start_health)
        .concurrent_updates(True)
        .build()
    )
    app.add_handler(CommandHandler("start", on_start))
    app.add_handler(CommandHandler("reset", on_reset))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, on_text))
    app.add_handler(MessageHandler(~filters.TEXT & ~filters.COMMAND, on_other))
    app.add_error_handler(on_error)
    return app


def main() -> None:
    if not TELEGRAM_TOKEN:
        raise SystemExit("TELEGRAM_TOKEN is missing")
    if not GEMINI_API_KEY:
        log.warning("GEMINI_API_KEY is missing — the bot will answer with a setup hint")

    app = build_app()
    if WEBHOOK_URL:
        log.info("starting in webhook mode at %s", WEBHOOK_URL)
        app.run_webhook(
            listen="0.0.0.0",
            port=PORT,
            url_path=TELEGRAM_TOKEN,
            webhook_url=f"{WEBHOOK_URL}/{TELEGRAM_TOKEN}",
            drop_pending_updates=False,
        )
    else:
        log.info("starting in long-polling mode")
        # keep messages sent while the free instance was asleep: Telegram queues them
        # and they get answered as soon as the service wakes up
        app.run_polling(drop_pending_updates=False)


if __name__ == "__main__":
    main()
