# Telegram AI chat bot (Egyptian Arabic)

A small Telegram bot that talks back in Egyptian colloquial Arabic and remembers
the last few messages of each chat. Runs on Python + python-telegram-bot, with
Google Gemini (free tier) as the brain, plus a study-files library.

## How it works

- `bot.py` long-polls the Telegram Bot API (no public URL needed) and keeps a
  per-chat history of the last 12 messages as context.
- Answers come from Gemini's free tier through its REST API, with a model
  fallback chain so one overloaded model does not take the bot down.
- A tiny HTTP server answers on `$PORT` so free hosts (Render) see a live port;
  `/version` on it returns the build string (`BUILD_VERSION`).
- `/start` greets and shows the study menu, `/reset` clears the conversation
  memory.

## Study files (fixed keyboard)

The menu is a fixed keyboard under the chat (`ReplyKeyboardMarkup`), the same
idea as the reference study bot: tapping a button sends its text as an ordinary
message, so the bot reads it like a normal message and answers with the next
keyboard. No inline buttons under a message for browsing.

- Main keyboard: one button per subject + القائمة الرئيسية. At most 20 buttons,
  2-3 in a row.
- Subject, branch, navigation, and file buttons display a leading emoji. The
  emoji is presentation-only: taps map back to the original subject/branch keys
  and file titles, so the pinned index stays unchanged.
- Subject → محاضرات / سكاشن (only the sections that hold files).
- Section → one button per file, labelled with the index `title` (falling back to
  `ملف N`), plus رجوع and القائمة الرئيسية. More than 15 files in one subject
  page with التالي / السابق.
- Tapping a file sends the PDF straight into the chat.
- Anything else the user types goes to the AI as usual, so the chat keeps
  working next to the menu.
- `/files` opens the same menu.

The PDFs live on Telegram (the bot only stores their `file_id`), and the index
that maps branch + subject + number to `file_id`, `name` and `title` is kept as
a JSON document pinned in the owner's chat, so it survives restarts and
redeploys. The owner uploads a PDF into the chat and picks branch, subject and
number from inline buttons (upload flow only).

## Run locally

```bash
pip install -r requirements.txt
TELEGRAM_TOKEN=... GEMINI_API_KEY=... python bot.py
```

## Deploy on Render (free plan)

1. Push this folder to a GitHub repository.
2. Render → New → Blueprint (or Web Service → Docker) → pick the repo.
3. Add the two secret env vars: `TELEGRAM_TOKEN`, `GEMINI_API_KEY`, and
   `OWNER_CHAT_ID` (the chat that holds the pinned index).
4. Deploy. Free instances sleep after 15 minutes without traffic; an outside
   ping every ~10 minutes keeps the bot awake.

## Tests

- `python3 test_e2e.py` — fake Bot API + the real handlers + a real Gemini call:
  the second answer still knows what the first message said.
- `python3 test_files.py` — the fixed keyboard end to end: `/start` and `/files`,
  subject → محاضرات/سكاشن → file → the PDF, admin upload, the AI fallback,
  keyboard size rules and restart recovery.
- `python3 test_webhook.py` — duplicate updates are answered once.
