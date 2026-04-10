"""
LLM client — minimal Claude wrapper used by content_review.py.

Supports both direct Anthropic API and OpenRouter via ANTHROPIC_BASE_URL.
Timeouts and token limits match the production orchestrator (ported from
phantom-pipeline@edb85d0: timeout=300s, max_tokens=16384).
"""

import os
import httpx

ANTHROPIC_API_KEY = os.getenv("ANTHROPIC_API_KEY", "")
ANTHROPIC_BASE_URL = os.getenv("ANTHROPIC_BASE_URL", "https://api.anthropic.com")


OPENROUTER_MODEL_MAP = {
    "claude-sonnet-4-20250514": "anthropic/claude-sonnet-4-6",
}


async def call_claude(system: str, user_msg: str, model: str = "claude-sonnet-4-20250514") -> str:
    """Call Anthropic API directly, or via OpenRouter if configured."""
    is_openrouter = "openrouter" in ANTHROPIC_BASE_URL
    if is_openrouter:
        model = OPENROUTER_MODEL_MAP.get(model, f"anthropic/{model}")
        async with httpx.AsyncClient(timeout=300) as client:
            resp = await client.post(
                f"{ANTHROPIC_BASE_URL}/chat/completions",
                headers={"Authorization": f"Bearer {ANTHROPIC_API_KEY}"},
                json={
                    "model": model,
                    "messages": [
                        {"role": "system", "content": system},
                        {"role": "user", "content": user_msg},
                    ],
                    "max_tokens": 16384,
                },
            )
            resp.raise_for_status()
            return resp.json()["choices"][0]["message"]["content"]
    else:
        async with httpx.AsyncClient(timeout=300) as client:
            resp = await client.post(
                f"{ANTHROPIC_BASE_URL}/v1/messages",
                headers={
                    "x-api-key": ANTHROPIC_API_KEY,
                    "anthropic-version": "2023-06-01",
                    "content-type": "application/json",
                },
                json={
                    "model": model,
                    "max_tokens": 16384,
                    "system": system,
                    "messages": [{"role": "user", "content": user_msg}],
                },
            )
            resp.raise_for_status()
            data = resp.json()
            return "".join(block["text"] for block in data["content"] if block["type"] == "text")
