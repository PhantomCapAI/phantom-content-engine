"""
Phantom Content Engine — content review + X posting pipeline for @phantomcap_ai.

Flow: raw input -> Claude drafter -> Claude editorial -> Telegram approval buttons
  -> on Approve: post thread to X via tweepy.

Carved out of PhantomCapAI/phantom-pipeline to separate content concerns from
the dev orchestrator.
"""

import os
from typing import Optional
from contextlib import asynccontextmanager

import asyncpg
import httpx
from fastapi import FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field

from content_review import gpt_draft, claude_editorial, send_telegram_draft
from twitter_poster import post_thread


# ─── Config ───────────────────────────────────────────────────────────

DATABASE_URL = os.getenv("DATABASE_URL", "")
OPS_TELEGRAM_BOT_TOKEN = os.getenv("OPS_TELEGRAM_BOT_TOKEN", "")
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "1516882079")


# ─── DB Pool ──────────────────────────────────────────────────────────

pool: Optional[asyncpg.Pool] = None


async def get_pool() -> asyncpg.Pool:
    global pool
    if pool is None:
        pool = await asyncpg.create_pool(DATABASE_URL, min_size=2, max_size=10)
    return pool


@asynccontextmanager
async def lifespan(app: FastAPI):
    p = await get_pool()
    await p.execute("""
        CREATE TABLE IF NOT EXISTS content_reviews (
            id SERIAL PRIMARY KEY,
            raw_input TEXT NOT NULL,
            gpt_draft TEXT,
            claude_final TEXT,
            platform VARCHAR(20) NOT NULL,
            tone VARCHAR(20) NOT NULL,
            status VARCHAR(20) NOT NULL DEFAULT 'pending',
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        );
    """)
    yield
    if pool:
        await pool.close()


# ─── App ──────────────────────────────────────────────────────────────

app = FastAPI(title="Phantom Content Engine", version="1.0.0", lifespan=lifespan)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


# ─── Telegram notify ─────────────────────────────────────────────────

async def notify(msg: str):
    """Fire-and-forget Telegram notification to the ops chat."""
    if not OPS_TELEGRAM_BOT_TOKEN:
        return
    try:
        async with httpx.AsyncClient() as client:
            await client.post(
                f"https://api.telegram.org/bot{OPS_TELEGRAM_BOT_TOKEN}/sendMessage",
                json={"chat_id": TELEGRAM_CHAT_ID, "text": msg, "parse_mode": "Markdown"},
                timeout=5,
            )
    except Exception:
        pass


# ─── Models ───────────────────────────────────────────────────────────

class ContentReviewRequest(BaseModel):
    raw_input: str
    platform: str = Field(..., pattern="^(x_thread|blog|telegram)$")
    tone: str = Field("rough", pattern="^(rough|professional|degen)$")
    max_posts: int = Field(5, ge=1, le=20)


# ─── Routes: Content Review ───────────────────────────────────────────

@app.post("/content/review")
async def content_review(body: ContentReviewRequest):
    """RAW INPUT -> Claude draft -> Claude editorial -> Telegram approval buttons."""
    p = await get_pool()

    row = await p.fetchrow(
        "INSERT INTO content_reviews (raw_input, platform, tone) VALUES ($1, $2, $3) RETURNING id",
        body.raw_input, body.platform, body.tone,
    )
    draft_id = row["id"]

    # Step 1: Claude drafts (function is named gpt_draft for historical reasons)
    gpt_result = await gpt_draft(body.raw_input, body.platform, body.tone, body.max_posts)
    await p.execute(
        "UPDATE content_reviews SET gpt_draft = $1, updated_at = NOW() WHERE id = $2",
        gpt_result, draft_id,
    )

    # Step 2: Claude editorial review
    claude_result = await claude_editorial(gpt_result, body.platform, body.tone)
    await p.execute(
        "UPDATE content_reviews SET claude_final = $1, updated_at = NOW() WHERE id = $2",
        claude_result, draft_id,
    )

    # Step 3: Send to Telegram for approval
    await send_telegram_draft(draft_id, claude_result, body.platform)

    return {
        "id": draft_id,
        "status": "pending",
        "platform": body.platform,
        "gpt_draft": gpt_result,
        "claude_final": claude_result,
        "message": "Draft sent to Telegram for approval",
    }


@app.get("/content/queue")
async def content_queue():
    """Return all pending content drafts."""
    p = await get_pool()
    rows = await p.fetch(
        "SELECT id, platform, tone, status, claude_final, created_at "
        "FROM content_reviews WHERE status = 'pending' ORDER BY created_at DESC"
    )
    return [dict(r) for r in rows]


@app.post("/content/{draft_id}/approve")
async def content_approve(draft_id: int):
    """Approve a content draft and post to X."""
    p = await get_pool()
    row = await p.fetchrow("SELECT * FROM content_reviews WHERE id = $1", draft_id)
    if not row:
        raise HTTPException(404, "Draft not found")
    if row["status"] != "pending":
        raise HTTPException(400, f"Draft is already {row['status']}")

    final_text = row["claude_final"] or row["gpt_draft"]
    tweet_ids = []

    try:
        results = post_thread(final_text)
        tweet_ids = [r["tweet_id"] for r in results]
        status = "posted"
        await notify(f"Content #{draft_id} posted to @phantomcap_ai. Tweet IDs: {tweet_ids}")
    except Exception as e:
        status = "approved"
        await notify(f"Content #{draft_id} approved but posting failed: {e}")

    await p.execute(
        "UPDATE content_reviews SET status = $1, updated_at = NOW() WHERE id = $2",
        status, draft_id,
    )
    return {"id": draft_id, "status": status, "tweet_ids": tweet_ids}


@app.post("/content/{draft_id}/reject")
async def content_reject(draft_id: int):
    """Reject a content draft — discarded."""
    p = await get_pool()
    row = await p.fetchrow("SELECT * FROM content_reviews WHERE id = $1", draft_id)
    if not row:
        raise HTTPException(404, "Draft not found")
    if row["status"] != "pending":
        raise HTTPException(400, f"Draft is already {row['status']}")
    await p.execute(
        "UPDATE content_reviews SET status = 'rejected', updated_at = NOW() WHERE id = $1", draft_id
    )
    await notify(f"Content #{draft_id} rejected and discarded.")
    return {"id": draft_id, "status": "rejected"}


# ─── Routes: Telegram Webhook (inline button callbacks only) ─────────

@app.post("/telegram/webhook")
async def telegram_webhook(request: Request):
    """Handle content-review inline button callbacks from Telegram.

    This service does NOT handle text commands — those belong to the dev
    orchestrator (phantom-pipeline) on a different bot.
    """
    body = await request.json()
    if "callback_query" not in body:
        return {"ok": True}
    return await _handle_content_callback(body)


async def _handle_content_callback(body: dict):
    """Handle inline keyboard button presses for content review."""
    callback = body.get("callback_query", {})
    data = callback.get("data", "")
    callback_id = callback.get("id", "")
    msg = callback.get("message", {}) or {}
    chat_id = str(msg.get("chat", {}).get("id", ""))
    message_id = msg.get("message_id")

    if chat_id != TELEGRAM_CHAT_ID:
        return {"ok": True}

    # Acknowledge the button press (removes spinner) and strip the inline
    # keyboard so the same draft can't be tapped twice.
    if OPS_TELEGRAM_BOT_TOKEN:
        async with httpx.AsyncClient(timeout=5) as client:
            if callback_id:
                try:
                    await client.post(
                        f"https://api.telegram.org/bot{OPS_TELEGRAM_BOT_TOKEN}/answerCallbackQuery",
                        json={"callback_query_id": callback_id},
                    )
                except Exception:
                    pass
            if message_id:
                try:
                    await client.post(
                        f"https://api.telegram.org/bot{OPS_TELEGRAM_BOT_TOKEN}/editMessageReplyMarkup",
                        json={"chat_id": int(chat_id), "message_id": message_id},
                    )
                except Exception:
                    pass

    p = await get_pool()

    if data.startswith("cr_approve_"):
        draft_id = int(data.split("_")[-1])
        row = await p.fetchrow("SELECT * FROM content_reviews WHERE id = $1", draft_id)
        if row and row["status"] == "pending":
            final_text = row["claude_final"] or row["gpt_draft"]
            try:
                results = post_thread(final_text)
                tweet_ids = [r["tweet_id"] for r in results]
                await p.execute(
                    "UPDATE content_reviews SET status = 'posted', updated_at = NOW() WHERE id = $1", draft_id
                )
                await notify(f"Content #{draft_id} posted to @phantomcap_ai. Tweet IDs: {tweet_ids}")
            except Exception as e:
                await p.execute(
                    "UPDATE content_reviews SET status = 'approved', updated_at = NOW() WHERE id = $1", draft_id
                )
                await notify(f"Content #{draft_id} approved but posting failed: {e}")

    elif data.startswith("cr_reject_"):
        draft_id = int(data.split("_")[-1])
        row = await p.fetchrow("SELECT * FROM content_reviews WHERE id = $1", draft_id)
        if row and row["status"] == "pending":
            await p.execute(
                "UPDATE content_reviews SET status = 'rejected', updated_at = NOW() WHERE id = $1", draft_id
            )
            await notify(f"Content #{draft_id} rejected and discarded.")

    elif data.startswith("cr_edit_"):
        draft_id = int(data.split("_")[-1])
        row = await p.fetchrow("SELECT * FROM content_reviews WHERE id = $1", draft_id)
        if row and row["status"] == "pending" and row["gpt_draft"]:
            claude_result = await claude_editorial(row["gpt_draft"], row["platform"], row["tone"])
            await p.execute(
                "UPDATE content_reviews SET claude_final = $1, updated_at = NOW() WHERE id = $2",
                claude_result, draft_id,
            )
            await send_telegram_draft(draft_id, claude_result, row["platform"])

    return {"ok": True}


# ─── Health ───────────────────────────────────────────────────────────

@app.get("/health")
async def health():
    return {"status": "alive", "service": "phantom-content-engine", "version": "1.0.0"}
