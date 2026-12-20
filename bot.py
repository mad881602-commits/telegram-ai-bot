"""Telegram bot — Egyptian Arabic AI chat + a study-files library.

Chat: every text message goes to Gemini (free tier) with the last few messages
of the chat as context.

Files: /files (or the 📚 button in /start) opens a button menu —
محاضرات / سكاشن / ملخصات درايف دفعه ٢٠٢٢ → subject → numbered item → the PDF.
The PDFs live on Telegram (the bot keeps their file_id, so nothing is stored or
paid for), and the small index that maps subject+number to file_id is kept as a
JSON document pinned in the owner's chat, so it survives restarts, redeploys and
the free host going to sleep. The owner uploads a PDF straight into the chat and
picks subject + number from buttons.

Env vars:
  TELEGRAM_TOKEN   BotFather token (required)
  GEMINI_API_KEY   Google AI Studio key (or GEMINI_API_KEY_FILE)
  GEMINI_MODELS    model fallback chain
  BOT_NAME         display name in the system prompt
  ALLOWED_USER_IDS chat is restricted to these Telegram user ids (empty = everyone)
  ADMIN_USER_IDS   who may upload files (empty = first uploader becomes owner)
  OWNER_CHAT_ID    chat that holds the index document (set it after the first upload)
  WEBHOOK_URL      public https base url; empty = long polling
  PORT             listen port (default 8080)
  HISTORY_TURNS    context messages kept per chat (default 12)
"""

import asyncio
import io
import json
import logging
import os
from collections import defaultdict, deque

import httpx
from telegram import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Update,
)
from telegram.constants import ChatAction
from telegram.ext import (
    Application,
    CallbackQueryHandler,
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
ADMIN_IDS = {
    int(x) for x in os.environ.get("ADMIN_USER_IDS", "").replace(" ", "").split(",") if x
}
# who may open the study-files library (empty = everyone with the bot link)
FILES_ALLOWED = {
    int(x)
    for x in os.environ.get("FILES_ALLOWED_USER_IDS", "").replace(" ", "").split(",")
    if x
}
OWNER_CHAT_ID = int(os.environ.get("OWNER_CHAT_ID", "0") or 0)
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
- لو حد سأل عن ملفات الدراسة قوله يفتح /files أو يضغط زرار 📚 الملفات.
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

history: dict = defaultdict(lambda: deque(maxlen=HISTORY_TURNS))
chat_locks: dict = defaultdict(asyncio.Lock)

_seen_ids: deque = deque(maxlen=1000)
_seen_set: set = set()


def already_handled(update: Update) -> bool:
    """Telegram re-delivers an update when the reply is slow (free host booting).
    Answer each update id once."""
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


# --------------------------------------------------------------------- chat


def extract_text(payload: dict) -> str:
    try:
        parts = payload["candidates"][0]["content"]["parts"]
    except (KeyError, IndexError):
        return ""
    return "".join(p.get("text", "") for p in parts if isinstance(p, dict)).strip()


async def ask_gemini(chat_id: int, user_text: str) -> str:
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

    log.error("all models failed, last error: %s", last_error)
    return "معلش، دماغي اتلخبطت دلوقتي. جرّب تبعت تاني بعد شوية."


def chunk(text: str, size: int = 4000) -> list:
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


def files_allowed(update: Update) -> bool:
    """Gate the study-files library when FILES_ALLOWED_USER_IDS is set."""
    if not FILES_ALLOWED:
        return True
    user = update.effective_user
    return bool(user and user.id in FILES_ALLOWED)


# -------------------------------------------------------------------- files

BRANCHES = {
    "lectures": "محاضرات",
    "sections": "سكاشن",
    "drive": "ملخصات درايف دفعه ٢٠٢٢",
}
SUBJECTS = [
    ("zoo", "علم حيوان"),
    ("botany", "علم نبات"),
    ("econ", "اقتصاد"),
    ("met", "أرصاد"),
    ("geophys", "فيزياء أراضي"),
    ("sport", "رياضة"),
    ("stats", "إحصاء"),
    ("org", "كيمياء عضوية"),
    ("inorg", "كيمياء غير عضوية"),
    ("insects", "علم حشرات"),
]
SUBJECT_NAME = dict(SUBJECTS)
EMPTY_INDEX = {"owner_id": None, "index_message_id": None, "items": {}}


class TelegramIndex:
    """Index JSON kept as a pinned document in the owner's chat."""

    def __init__(self, bot) -> None:
        self.bot = bot
        self.data = json.loads(json.dumps(EMPTY_INDEX))
        if OWNER_CHAT_ID:
            self.data["owner_id"] = OWNER_CHAT_ID
        self._lock = asyncio.Lock()

    @property
    def owner_id(self):
        return self.data.get("owner_id")

    async def load(self) -> None:
        owner = self.data.get("owner_id")
        if not owner:
            return
        try:
            chat = await self.bot.get_chat(owner)
            pinned = getattr(chat, "pinned_message", None)
            doc = getattr(pinned, "document", None) if pinned else None
            if not doc:
                log.warning("no pinned index document in owner chat %s", owner)
                return
            tg_file = await self.bot.get_file(doc.file_id)
            raw = await tg_file.download_as_bytearray()
            self.data = json.loads(bytes(raw).decode("utf-8"))
            log.info(
                "index loaded: owner %s, branches %s",
                self.data.get("owner_id"),
                list(self.data.get("items", {})),
            )
        except Exception:
            log.exception("could not load the index from Telegram")

    async def save(self) -> None:
        owner = self.data.get("owner_id")
        if not owner:
            return
        async with self._lock:
            payload = json.dumps(self.data, ensure_ascii=False, indent=1).encode("utf-8")
            msg = await self.bot.send_document(
                chat_id=owner,
                document=io.BytesIO(payload),
                filename="study-index.json",
                caption="فهرس ملفات البوت (متلمسوش)",
                disable_notification=True,
            )
            old = self.data.get("index_message_id")
            self.data["index_message_id"] = msg.message_id
            try:
                await self.bot.pin_chat_message(
                    chat_id=owner, message_id=msg.message_id, disable_notification=True
                )
            except Exception:
                log.exception("could not pin the index document")
            if old:
                try:
                    await self.bot.delete_message(chat_id=owner, message_id=old)
                except Exception:
                    pass

    def items(self, branch: str, subject: str) -> dict:
        return self.data.setdefault("items", {}).setdefault(branch, {}).setdefault(
            subject, {}
        )

    def put(self, branch: str, subject: str, number: str, file_id: str, name: str, title=None):
        items = self.items(branch, subject)
        existing_title = items.get(number, {}).get("title")
        entry = {"fid": file_id, "name": name}
        selected_title = title if title is not None else existing_title
        if selected_title is not None:
            entry["title"] = selected_title
        items[number] = entry

    def get(self, branch: str, subject: str, number: str):
        return self.items(branch, subject).get(number)


index: TelegramIndex | None = None
pending: dict = {}


def is_admin(user_id) -> bool:
    if ADMIN_IDS:
        return user_id in ADMIN_IDS
    return bool(index and index.owner_id == user_id)


def kb_main() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [InlineKeyboardButton(label, callback_data=f"F:b:{key}")]
            for key, label in BRANCHES.items()
        ]
    )


def kb_subjects(branch: str, upload: bool = False) -> InlineKeyboardMarkup:
    rows, row = [], []
    prefix = "F:us" if upload else "F:s"
    for key, label in SUBJECTS:
        row.append(InlineKeyboardButton(label, callback_data=f"{prefix}:{branch}:{key}"))
        if len(row) == 2:
            rows.append(row)
            row = []
    if row:
        rows.append(row)
    rows.append(
        [InlineKeyboardButton("إلغاء" if upload else "رجوع", callback_data="F:main")]
    )
    return InlineKeyboardMarkup(rows)


def kb_items(branch: str, subject: str) -> InlineKeyboardMarkup:
    numbers = sorted(index.items(branch, subject).keys(), key=lambda x: int(x))
    rows, row = [], []
    for num in numbers:
        item = index.get(branch, subject, num) or {}
        label = item.get("title") or f"ملف {num}"
        row.append(
            InlineKeyboardButton(label, callback_data=f"F:f:{branch}:{subject}:{num}")
        )
        if len(row) == 4:
            rows.append(row)
            row = []
    if row:
        rows.append(row)
    rows.append([InlineKeyboardButton("رجوع", callback_data=f"F:b:{branch}")])
    return InlineKeyboardMarkup(rows)


def kb_numbers(branch: str, subject: str, up_to: int = 20) -> InlineKeyboardMarkup:
    rows, row = [], []
    for n in range(1, up_to + 1):
        row.append(InlineKeyboardButton(str(n), callback_data=f"F:un:{branch}:{subject}:{n}"))
        if len(row) == 5:
            rows.append(row)
            row = []
    if row:
        rows.append(row)
    rows.append([InlineKeyboardButton("إلغاء", callback_data="F:main")])
    return InlineKeyboardMarkup(rows)


FILES_HINT = "📚 الملفات"
FILES_CLOSED_TEXT = "الملفات دي مش متاحة للحساب ده 🙏"


async def show_files_menu(message, edit: bool = False) -> None:
    text = f"{BOT_NAME} — ملفات الدراسة:\nاختار القسم:"
    markup = kb_main()
    if edit:
        await message.edit_message_text(text, reply_markup=markup)
    else:
        await message.reply_text(text, reply_markup=markup)


async def on_files(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if already_handled(update):
        return
    if not files_allowed(update):
        await update.message.reply_text(FILES_CLOSED_TEXT)
        return
    await show_files_menu(update.message)


async def on_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    data = query.data or ""
    await query.answer()
    if not data.startswith("F:"):
        return
    if not files_allowed(update):
        await query.edit_message_text(FILES_CLOSED_TEXT)
        return
    parts = data.split(":")
    chat_id = update.effective_chat.id

    if data == "F:main":
        pending.pop(chat_id, None)
        await query.edit_message_text(
            f"{BOT_NAME} — ملفات الدراسة:\nاختار القسم:", reply_markup=kb_main()
        )
        return

    if parts[1] == "b" and len(parts) == 3:
        branch = parts[2]
        await query.edit_message_text(
            f"{BRANCHES[branch]} — اختار المادة:", reply_markup=kb_subjects(branch)
        )
        return

    if parts[1] == "s" and len(parts) == 4:
        branch, subject = parts[2], parts[3]
        markup = kb_items(branch, subject)
        if len(markup.inline_keyboard) == 1:
            await query.edit_message_text(
                f"{BRANCHES[branch]} / {SUBJECT_NAME[subject]} — مفيش ملفات مرفوعة لسه.",
                reply_markup=markup,
            )
            return
        await query.edit_message_text(
            f"{BRANCHES[branch]} / {SUBJECT_NAME[subject]} — اختار الملف:",
            reply_markup=markup,
        )
        return

    if parts[1] == "f" and len(parts) == 5:
        branch, subject, number = parts[2], parts[3], parts[4]
        item = index.get(branch, subject, number)
        if not item:
            await query.answer("الملف مش موجود", show_alert=True)
            return
        await context.bot.send_chat_action(
            chat_id=chat_id, action=ChatAction.UPLOAD_DOCUMENT
        )
        await context.bot.send_document(
            chat_id=chat_id,
            document=item["fid"],
            caption=f"{BRANCHES[branch]} · {SUBJECT_NAME[subject]} · {item.get('name', number)}",
        )
        return

    # ---- admin upload flow
    if parts[1] == "u" and len(parts) == 3:
        if chat_id not in pending:
            await query.edit_message_text("ابعت الملف الأول.")
            return
        branch = parts[2]
        pending[chat_id]["branch"] = branch
        await query.edit_message_text(
            f"{BRANCHES[branch]} — اختار المادة:",
            reply_markup=kb_subjects(branch, upload=True),
        )
        return

    if parts[1] == "us" and len(parts) == 4:
        state = pending.get(chat_id)
        if not state:
            await query.edit_message_text("ابعت الملف الأول.")
            return
        branch, subject = parts[2], parts[3]
        state["branch"], state["subject"] = branch, subject
        await query.edit_message_text(
            f"{BRANCHES[branch]} / {SUBJECT_NAME[subject]} — رقم الملف كام؟",
            reply_markup=kb_numbers(branch, subject),
        )
        return

    if parts[1] == "un" and len(parts) == 5:
        state = pending.get(chat_id)
        if not state:
            await query.edit_message_text("ابعت الملف الأول.")
            return
        branch, subject, number = parts[2], parts[3], parts[4]
        index.put(branch, subject, number, state["fid"], state.get("name") or f"ملف {number}")
        await index.save()
        pending.pop(chat_id, None)
        log.info("stored %s/%s/%s for chat %s", branch, subject, number, chat_id)
        await query.edit_message_text(
            f"تمام ✅\n{BRANCHES[branch]} / {SUBJECT_NAME[subject]} / رقم {number}",
            reply_markup=kb_main(),
        )
        return


async def on_document(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if already_handled(update):
        return
    message = update.message
    chat_id = update.effective_chat.id
    user_id = update.effective_user.id if update.effective_user else None
    doc = message.document

    admin = is_admin(user_id)
    can_claim = bool(index) and index.owner_id is None and (admin or not ADMIN_IDS)
    if not admin and not can_claim:
        await message.reply_text("رفع الملفات للمسؤول بس 🙏")
        return
    if can_claim:
        index.data["owner_id"] = chat_id
        await index.save()
        log.info("owner claimed by chat %s (set OWNER_CHAT_ID=%s)", chat_id, chat_id)

    pending[chat_id] = {"fid": doc.file_id, "name": doc.file_name or "ملف"}
    await message.reply_text(
        f"استلمت: {doc.file_name or 'ملف'}\n"
        f"أحطه في {BRANCHES['lectures']} ولا {BRANCHES['sections']} ولا {BRANCHES['drive']}؟",
        reply_markup=InlineKeyboardMarkup(
            [
                [InlineKeyboardButton(BRANCHES["lectures"], callback_data="F:u:lectures")],
                [InlineKeyboardButton(BRANCHES["sections"], callback_data="F:u:sections")],
                [InlineKeyboardButton(BRANCHES["drive"], callback_data="F:u:drive")],
            ]
        ),
    )


# ----------------------------------------------------------------- handlers


async def on_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if already_handled(update):
        return
    await update.message.reply_text(
        f"أهلًا! أنا {BOT_NAME} 🤖\n"
        "اتكلم معايا بأي حاجة، وأنا فاكر اللي قلته قبل كده في نفس المحادثة.\n"
        "وعندك مكتبة ملفات الدراسة تحت 👇",
        reply_markup=InlineKeyboardMarkup(
            [[InlineKeyboardButton(FILES_HINT, callback_data="F:main")]]
        ),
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
        await update.message.reply_text(
            "الشات الذكي خاص بحسام 🙏\nلو عايز ملفات الدراسة اضغط /files"
        )
        return

    chat_id = update.effective_chat.id
    user_text = update.message.text.strip()[:4000]
    if not user_text:
        return

    async with chat_locks[chat_id]:
        try:
            await context.bot.send_chat_action(chat_id=chat_id, action=ChatAction.TYPING)
        except Exception:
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
            "أنا بفهم الكلام المكتوب والملفات بس دلوقتي. اكتب لي اللي عايزه 🙏"
        )


async def on_error(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
    log.exception("handler error", exc_info=context.error)


async def health_server() -> None:
    """Tiny HTTP server so free hosts see an open port (polling mode only)."""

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


async def post_init(app: Application) -> None:
    global index
    index = TelegramIndex(app.bot)
    await index.load()
    if WEBHOOK_URL:
        return  # the webhook server owns PORT in this mode
    asyncio.create_task(health_server())


def build_app() -> Application:
    app = (
        Application.builder()
        .token(TELEGRAM_TOKEN)
        .post_init(post_init)
        .concurrent_updates(True)
        .build()
    )
    app.add_handler(CommandHandler("start", on_start))
    app.add_handler(CommandHandler("reset", on_reset))
    app.add_handler(CommandHandler("files", on_files))
    app.add_handler(CallbackQueryHandler(on_callback))
    app.add_handler(MessageHandler(filters.Document.ALL, on_document))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, on_text))
    app.add_handler(MessageHandler(~filters.TEXT & ~filters.COMMAND, on_other))
    app.add_error_handler(on_error)
    return app


def main() -> None:
    if not TELEGRAM_TOKEN:
        raise SystemExit("TELEGRAM_TOKEN is missing")
    if not GEMINI_API_KEY:
        log.warning("GEMINI_API_KEY is missing — the bot will answer with a setup hint")
    if not OWNER_CHAT_ID:
        log.warning(
            "OWNER_CHAT_ID is not set: the first admin upload claims the chat; "
            "set OWNER_CHAT_ID afterwards so the file index survives restarts"
        )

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
        app.run_polling(drop_pending_updates=False)


if __name__ == "__main__":
    main()
