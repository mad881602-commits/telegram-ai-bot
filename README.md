# Telegram AI chat bot (Egyptian Arabic)

A small Telegram bot that talks back in Egyptian colloquial Arabic and remembers
the last few messages of each chat. Runs on Python + python-telegram-bot, with
Google Gemini (free tier) as the brain.

## How it works

- `bot.py` long-polls the Telegram Bot API (no public URL needed) and keeps a
  per-chat history of the last 12 messages as context.
- Answers come from Gemini's free tier through its REST API, with a model
  fallback chain so one overloaded model does not take the bot down.
- A tiny HTTP server answers on `$PORT` so free hosts (Render) see a live port.
- `/start` greets, `/reset` clears the conversation memory.

## Run locally

```bash
pip install -r requirements.txt
TELEGRAM_TOKEN=... GEMINI_API_KEY=... python bot.py
```

## Deploy on Render (free plan)

1. Push this folder to a GitHub repository.
2. Render → New → Blueprint (or Web Service → Docker) → pick the repo.
3. Add the two secret env vars: `TELEGRAM_TOKEN`, `GEMINI_API_KEY`.
4. Deploy. Free instances sleep after 15 minutes without traffic; an outside
   ping every ~10 minutes keeps the bot awake.

## Test without Telegram

`python3 test_e2e.py` starts a fake Bot API server, feeds two messages through
the real handlers and a real Gemini call, and checks that the second answer
still knows what the first message said.
