# Phantom Content Engine

Content review + X posting pipeline for [@phantomcap_ai](https://x.com/phantomcap_ai).

## Flow

```
raw input
  → Claude drafter      (brand voice, platform-aware)
  → Claude editorial    (slop filter, hashtag kill, financial-advice scrub)
  → Telegram approval   (inline Approve / Reject / Edit buttons)
  → Approve → post thread to X (tweepy v2 Client)
```

Carved out of `PhantomCapAI/phantom-pipeline` so the dev orchestrator and the
content service can deploy, scale, and fail independently.

## Routes

| Method | Path | Purpose |
|---|---|---|
| POST | `/content/review` | Submit raw research; returns a pending draft_id and sends Telegram buttons |
| GET | `/content/queue` | List pending drafts |
| POST | `/content/{draft_id}/approve` | HTTP approve path (also available via Telegram buttons) |
| POST | `/content/{draft_id}/reject` | HTTP reject path |
| POST | `/telegram/webhook` | Telegram webhook — **callback_query only** (inline buttons) |
| GET | `/health` | Liveness probe |

## Required env vars

| Variable | Purpose |
|---|---|
| `DATABASE_URL` | Postgres connection string (asyncpg) |
| `ANTHROPIC_API_KEY` | Claude API key (or OpenRouter key if `ANTHROPIC_BASE_URL` points at OpenRouter) |
| `ANTHROPIC_BASE_URL` | Optional — set to `https://openrouter.ai/api` to route through OpenRouter |
| `OPS_TELEGRAM_BOT_TOKEN` | Bot token for the content-review bot (sends approval messages, receives button presses) |
| `TELEGRAM_CHAT_ID` | Ops chat ID (default: `1516882079`) |
| `TWITTER_API_KEY` | OAuth 1.0a consumer key |
| `TWITTER_API_SECRET` | OAuth 1.0a consumer secret |
| `TWITTER_ACCESS_TOKEN` | OAuth 1.0a access token (must be from a Read+Write app) |
| `TWITTER_ACCESS_TOKEN_SECRET` | OAuth 1.0a access token secret |

## Database

One table, auto-created on startup:

```sql
CREATE TABLE content_reviews (
    id SERIAL PRIMARY KEY,
    raw_input TEXT NOT NULL,
    gpt_draft TEXT,
    claude_final TEXT,
    platform VARCHAR(20) NOT NULL,     -- x_thread | blog | telegram
    tone VARCHAR(20) NOT NULL,         -- rough | professional | degen
    status VARCHAR(20) NOT NULL DEFAULT 'pending',
                                       -- pending | posted | approved | rejected
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
```

## Telegram webhook

Register the webhook once per bot, pointing at this service:

```
curl "https://api.telegram.org/bot<OPS_TELEGRAM_BOT_TOKEN>/setWebhook?url=https://<service-host>/telegram/webhook"
```

The handler only processes `callback_query` bodies — text commands are
ignored and return `{"ok": true}`.

## Local dev

```
cd api
pip install -r requirements.txt
uvicorn main:app --reload --port 8080
```
