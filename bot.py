"""Telegram bot — Egyptian Arabic AI chat + a study-files library.

Chat: every text message goes to Gemini (free tier) with the last few messages
of the chat as context.

Files: a fixed keyboard at the bottom of the chat (ReplyKeyboardMarkup, the same
idea as the reference study bot) — محاضرات / سكاشن → subject → item name → the
PDF. Tapping a button sends its text as an ordinary message, so the bot reads it
like a normal message and answers with the next keyboard. /files and /start open
the same menu. The PDFs live on Telegram (the bot keeps their file_id, so nothing
is stored or paid for), and the small index that maps subject+number to file_id
is kept as a JSON document pinned in the owner's chat, so it survives restarts,
redeploys and the free host going to sleep. The owner uploads a PDF straight into
the chat and picks branch + subject + number from buttons.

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
import hashlib
import io
import json
import logging
import os
from collections import defaultdict, deque

import httpx
from telegram import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    ReplyKeyboardMarkup,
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
# httpx and httpcore log full request URLs at INFO, and every Telegram API
# URL contains the bot token, so keep those libraries quiet: the token must
# never reach the host's log stream.
for _noisy in ("httpx", "httpcore", "urllib3"):
    logging.getLogger(_noisy).setLevel(logging.WARNING)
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
BUILD_VERSION = os.environ.get("BUILD_VERSION", "emoji-reply-keyboard-2026-12-20").strip()

SYSTEM_PROMPT = f"""انت {BOT_NAME}، مساعد ذكي بتكلم المستخدم بالعامية المصرية.
- ردودك قصيرة وطبيعية زي ما الأصحاب بيتكلموا، من غير فصحى ولا كلام رسمي.
- فاهم سياق المحادثة اللي فاتت واستخدمه (لو المستخدم قال "هو" أو "ده" اعرف هو بيقصد ايه).
- لو مش متأكد من حاجة قول مش متأكد، وما تخترعش معلومات ولا أرقام.
- ما تقولش انك موديل أو شركة، انت بس مساعد المستخدم.
- لو حد سأل عن ملفات الدراسة قوله يفتح /files أو يضغط الأزرار اللي تحت الشات.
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

# --- fixed keyboard labels (they are sent back to the bot as plain messages) --
HOME_LABEL = "القائمة الرئيسية"
BACK_LABEL = "رجوع"
NEXT_LABEL = "التالي"
PREV_LABEL = "السابق"
HOME_BUTTON_LABEL = "🏠 " + HOME_LABEL
BACK_BUTTON_LABEL = "↩️ " + BACK_LABEL
NEXT_BUTTON_LABEL = "➡️ " + NEXT_LABEL
PREV_BUTTON_LABEL = "⬅️ " + PREV_LABEL
SUBJECT_EMOJI = {
    "zoo": "🐾",
    "botany": "🌱",
    "econ": "💰",
    "met": "🌦️",
    "geophys": "🌍",
    "sport": "➗",
    "stats": "📊",
    "org": "🧪",
    "inorg": "⚗️",
    "insects": "🦋",
}
BRANCH_EMOJI = {"lectures": "📚", "sections": "📝", "drive": "📎"}
ITEM_EMOJI = "📄"
MAX_BUTTONS = 20          # Telegram allows more, but keep every keyboard small
ITEMS_PER_PAGE = 15       # + 2 paging + 2 nav = 19 buttons at most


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
        """Writable view (used by the admin upload flow)."""
        return self.data.setdefault("items", {}).setdefault(branch, {}).setdefault(
            subject, {}
        )

    def peek(self, branch: str, subject: str) -> dict:
        """Read-only view: never creates empty branches/subjects."""
        return (
            (self.data.get("items") or {}).get(branch, {}).get(subject, {}) or {}
        )

    def branch_keys(self) -> list:
        items = self.data.get("items") or {}
        keys = [key for key in BRANCHES if any((items.get(key) or {}).values())]
        if keys:
            return keys
        # index not loaded yet: offer every branch so the menu is never empty
        return list(BRANCHES)

    def subject_keys(self, branch: str) -> list:
        items = (self.data.get("items") or {}).get(branch) or {}
        known = [key for key, _ in SUBJECTS if items.get(key)]
        extra = [key for key in items if key not in SUBJECT_NAME and items.get(key)]
        return known + extra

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
# chat_id -> {"branch": ..., "subject": ..., "page": N} for the fixed keyboard
nav: dict = {}


def is_admin(user_id) -> bool:
    if ADMIN_IDS:
        return user_id in ADMIN_IDS
    return bool(index and index.owner_id == user_id)


def branch_label(key: str) -> str:
    return BRANCHES.get(key, key)


def subject_label(key: str) -> str:
    return SUBJECT_NAME.get(key, key)


# ------------------------------------------------------- fixed (reply) menus


def rkb(rows: list) -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(rows, resize_keyboard=True, is_persistent=True)


def item_entries(branch: str, subject: str) -> list:
    """[(number, label)] sorted by number, labels taken from the index."""
    items = index.peek(branch, subject) if index else {}
    entries, used = [], set()
    for number in sorted(items, key=lambda x: int(x)):
        item = items.get(number) or {}
        label = item.get("title") or f"ملف {number}"
        if label in used:
            label = f"{label} ({number})"
        used.add(label)
        entries.append((number, label))
    return entries


def pack_rows(labels: list, per_row: int = 3) -> list:
    """2-3 buttons in every row: never leave a row with a single button."""
    n = len(labels)
    rows, i = [], 0
    while n - i > per_row:
        take = per_row
        if n - i - take == 1 and per_row > 2:
            take = per_row - 1
        rows.append(labels[i : i + take])
        i += take
    rows.append(labels[i:])
    return rows


def menu_subjects() -> list:
    """Main-keyboard buttons: subjects that actually hold at least one file."""
    if not index:
        return [key for key, _ in SUBJECTS]
    keys = [key for key, _ in SUBJECTS if any(index.peek(b, key) for b in BRANCHES)]
    # index still empty (first boot): show every subject so the menu works
    return keys or [key for key, _ in SUBJECTS]


def subject_branches(subject: str) -> list:
    """محاضرات / سكاشن that hold files for this subject."""
    if not index:
        return list(BRANCHES)
    keys = [branch for branch in BRANCHES if index.peek(branch, subject)]
    return keys or list(BRANCHES)


def subject_button_label(key: str) -> str:
    return f"{SUBJECT_EMOJI.get(key, '📚')} {subject_label(key)}"


def branch_button_label(key: str) -> str:
    return f"{BRANCH_EMOJI.get(key, '📚')} {branch_label(key)}"


def item_button_label(label: str) -> str:
    return f"{ITEM_EMOJI} {label}"


def kb_main_reply() -> ReplyKeyboardMarkup:
    """Fixed keyboard under the chat: a button per subject + القائمة الرئيسية."""
    labels = [subject_button_label(key) for key in menu_subjects()] + [HOME_BUTTON_LABEL]
    return rkb(pack_rows(labels))


def kb_branch_reply(subject: str) -> ReplyKeyboardMarkup:
    labels = [branch_button_label(key) for key in subject_branches(subject)]
    labels += [BACK_BUTTON_LABEL, HOME_BUTTON_LABEL]
    return rkb(pack_rows(labels))


def kb_subjects_reply(branch: str) -> ReplyKeyboardMarkup:
    keys = index.subject_keys(branch) if index else []
    keys = keys or [key for key, _ in SUBJECTS]
    labels = [subject_button_label(key) for key in keys] + [BACK_BUTTON_LABEL, HOME_BUTTON_LABEL]
    return rkb(pack_rows(labels))


def kb_items_reply(branch: str, subject: str, page: int = 0) -> ReplyKeyboardMarkup:
    entries = item_entries(branch, subject)
    pages = max(1, (len(entries) + ITEMS_PER_PAGE - 1) // ITEMS_PER_PAGE)
    page = max(0, min(page, pages - 1))
    labels = [item_button_label(label) for _, label in entries[page * ITEMS_PER_PAGE : (page + 1) * ITEMS_PER_PAGE]]
    if page > 0:
        labels.append(PREV_BUTTON_LABEL)
    if page < pages - 1:
        labels.append(NEXT_BUTTON_LABEL)
    labels += [BACK_BUTTON_LABEL, HOME_BUTTON_LABEL]
    return rkb(pack_rows(labels))


# ------------------------------------------------------- inline menus (upload)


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
    rows, row = [], []
    for number, label in item_entries(branch, subject):
        row.append(
            InlineKeyboardButton(label, callback_data=f"F:f:{branch}:{subject}:{number}")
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
MENU_TEXT = "ملفات الدراسة — اختار القسم من الأزرار اللي تحت 👇"


async def show_main_menu(message) -> None:
    await message.reply_text(
        f"{BOT_NAME} — ملفات الدراسة:\nاختار المادة من الأزرار اللي تحت 👇",
        reply_markup=kb_main_reply(),
    )


async def show_branches(message, subject: str) -> None:
    await message.reply_text(
        f"{subject_label(subject)} — عايز {BRANCHES['lectures']} ولا {BRANCHES['sections']}؟",
        reply_markup=kb_branch_reply(subject),
    )


async def show_subjects(message, branch: str) -> None:
    await message.reply_text(
        f"{branch_label(branch)} — اختار المادة:", reply_markup=kb_subjects_reply(branch)
    )


async def show_items(message, branch: str, subject: str, page: int = 0) -> None:
    entries = item_entries(branch, subject)
    if not entries:
        await message.reply_text(
            f"{branch_label(branch)} / {subject_label(subject)} — مفيش ملفات مرفوعة لسه.",
            reply_markup=kb_branch_reply(subject),
        )
        return
    await message.reply_text(
        f"{branch_label(branch)} / {subject_label(subject)} — اختار الملف:",
        reply_markup=kb_items_reply(branch, subject, page),
    )


async def send_study_file(message, context: ContextTypes.DEFAULT_TYPE, branch: str,
                          subject: str, number: str) -> None:
    item = index.peek(branch, subject).get(number) if index else None
    if not item:
        await message.reply_text("الملف مش موجود 🙏", reply_markup=kb_main_reply())
        return
    chat_id = message.chat_id
    page = (nav.get(chat_id) or {}).get("page", 0)
    try:
        await context.bot.send_chat_action(
            chat_id=chat_id, action=ChatAction.UPLOAD_DOCUMENT
        )
    except Exception:
        pass
    try:
        await context.bot.send_document(
            chat_id=chat_id,
            document=item["fid"],
            caption=(
                f"{branch_label(branch)} · {subject_label(subject)} · "
                f"{item.get('title') or item.get('name', number)}"
            ),
            reply_markup=kb_items_reply(branch, subject, page),
        )
    except Exception:
        log.exception("could not send file %s/%s/%s", branch, subject, number)
        await message.reply_text(
            "الملف ده مش راضي يتبعت دلوقتي 🙏 جرّب تاني بعد شوية.",
            reply_markup=kb_items_reply(branch, subject, page),
        )


async def handle_menu_text(update: Update, context: ContextTypes.DEFAULT_TYPE, text: str) -> bool:
    """Answer a tap on the fixed keyboard. True = it was a menu button, False =
    ordinary chat that goes to the AI."""
    message = update.message
    chat_id = update.effective_chat.id
    state = nav.get(chat_id) or {}
    subjects = menu_subjects()

    if text in (HOME_LABEL, HOME_BUTTON_LABEL):
        nav.pop(chat_id, None)
        await show_main_menu(message)
        return True

    # Map displayed labels (including their emoji) back to the stable index keys.
    # Keep the raw labels as aliases so a keyboard already open during deploy
    # continues to work until /start or /files refreshes it.
    for key in subjects:
        if text in (subject_label(key), subject_button_label(key)):
            nav[chat_id] = {"subject": key, "page": 0}
            await show_branches(message, key)
            return True

    # Branch labels are presentation only; branch keys remain unchanged.
    for key, label in BRANCHES.items():
        if text in (label, branch_button_label(key)):
            subject = state.get("subject")
            if subject and index and index.peek(key, subject):
                nav[chat_id] = {"subject": subject, "branch": key, "page": 0}
                await show_items(message, key, subject)
                return True
            if index and index.subject_keys(key):
                nav[chat_id] = {"branch": key, "page": 0}
                await show_subjects(message, key)
                return True
            await message.reply_text(
                f"{branch_label(key)} — مفيش ملفات لسه.", reply_markup=kb_main_reply()
            )
            return True

    if text in (BACK_LABEL, BACK_BUTTON_LABEL):
        if state.get("subject") and state.get("branch"):
            nav[chat_id] = {"subject": state["subject"], "page": 0}
            await show_branches(message, state["subject"])
        else:
            nav.pop(chat_id, None)
            await show_main_menu(message)
        return True

    subject = state.get("subject")
    branch = state.get("branch")
    if subject and branch:
        entries = item_entries(branch, subject)
        if text in (NEXT_LABEL, NEXT_BUTTON_LABEL, PREV_LABEL, PREV_BUTTON_LABEL):
            step = 1 if text in (NEXT_LABEL, NEXT_BUTTON_LABEL) else -1
            page = max(0, state.get("page", 0) + step)
            nav[chat_id] = {"subject": subject, "branch": branch, "page": page}
            await show_items(message, branch, subject, page)
            return True
        for number, label in entries:
            if text in (label, item_button_label(label)):
                await send_study_file(message, context, branch, subject, number)
                return True

    # 3) no menu state (older keyboard, restart): a file name typed by hand still
    # finds its file when it is unique in the library.
    hits = []
    if index:
        for branch_key in index.branch_keys():
            for subject_key in index.subject_keys(branch_key):
                for number, label in item_entries(branch_key, subject_key):
                    if text in (label, item_button_label(label)):
                        hits.append((branch_key, subject_key, number))
    if len(hits) == 1:
        branch_key, subject_key, number = hits[0]
        nav[chat_id] = {"subject": subject_key, "branch": branch_key, "page": 0}
        await send_study_file(message, context, branch_key, subject_key, number)
        return True
    if len(hits) > 1:
        await message.reply_text(
            "فيه أكتر من ملف بنفس الاسم. اختار المادة الأول 👇",
            reply_markup=kb_main_reply(),
        )
        return True
    return False


async def on_files(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if already_handled(update):
        return
    if not files_allowed(update):
        await update.message.reply_text(FILES_CLOSED_TEXT)
        return
    await show_main_menu(update.message)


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
        nav.pop(chat_id, None)
        await query.edit_message_text(
            f"{BOT_NAME} — ملفات الدراسة:\nاختار القسم:",
            reply_markup=kb_main(),
        )
        return

    if parts[1] == "b" and len(parts) == 3:
        branch = parts[2]
        await query.edit_message_text(
            f"{branch_label(branch)} — اختار المادة:", reply_markup=kb_subjects(branch)
        )
        return

    if parts[1] == "s" and len(parts) == 4:
        branch, subject = parts[2], parts[3]
        markup = kb_items(branch, subject)
        if len(markup.inline_keyboard) == 1:
            await query.edit_message_text(
                f"{branch_label(branch)} / {subject_label(subject)} — مفيش ملفات مرفوعة لسه.",
                reply_markup=markup,
            )
            return
        await query.edit_message_text(
            f"{branch_label(branch)} / {subject_label(subject)} — اختار الملف:",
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
            caption=f"{branch_label(branch)} · {subject_label(subject)} · {item.get('name', number)}",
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
            f"{branch_label(branch)} — اختار المادة:",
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
            f"{branch_label(branch)} / {subject_label(subject)} — رقم الملف كام؟",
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
            f"تمام ✅\n{branch_label(branch)} / {subject_label(subject)} / رقم {number}",
        )
        await context.bot.send_message(
            chat_id=chat_id,
            text="القائمة تحت 👇",
            reply_markup=kb_main_reply(),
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
        "ومكتبة ملفات الدراسة تحت 👇",
        reply_markup=kb_main_reply(),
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
    user_text = update.message.text.strip()
    if not user_text:
        return
    if not allowed(update):
        await update.message.reply_text(
            "الشات الذكي خاص بحسام 🙏\nلو عايز ملفات الدراسة اضغط /files"
        )
        return

    if files_allowed(update) and await handle_menu_text(update, context, user_text):
        return

    chat_id = update.effective_chat.id
    user_text = user_text[:4000]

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
        request = b""
        try:
            request = await asyncio.wait_for(reader.read(1024), timeout=5)
        except Exception:
            pass
        path = b"/"
        parts = request.split(b" ")
        if len(parts) > 1:
            path = parts[1]
        body = BUILD_VERSION.encode() if path.startswith(b"/version") else b"ok"
        writer.write(
            b"HTTP/1.1 200 OK\r\nContent-Type: text/plain; charset=utf-8\r\nContent-Length: "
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
        # Never put the bot token in the webhook path: the host logs every
        # request path, which would publish the token in the deploy logs.
        # A value derived from the token (so it rotates with it) plus
        # Telegram's secret header keeps the endpoint private.
        webhook_path = hashlib.sha256(f"webhook-path:{TELEGRAM_TOKEN}".encode()).hexdigest()[:40]
        webhook_secret = hashlib.sha256(f"webhook-secret:{TELEGRAM_TOKEN}".encode()).hexdigest()[:32]
        log.info("starting in webhook mode at %s", WEBHOOK_URL)
        app.run_webhook(
            listen="0.0.0.0",
            port=PORT,
            url_path=webhook_path,
            webhook_url=f"{WEBHOOK_URL}/{webhook_path}",
            secret_token=webhook_secret,
            drop_pending_updates=False,
        )
    else:
        log.info("starting in long-polling mode")
        app.run_polling(drop_pending_updates=False)


if __name__ == "__main__":
    main()
