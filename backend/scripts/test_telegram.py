"""Smoke-test the Watchlist Signals Telegram bot.

Posts ONE test message to the channel defined by WATCHLIST_BOT_TOKEN +
WATCHLIST_CHAT_ID so you can verify the bot is wired correctly before
flipping ALERTS_ENABLED=true in production.

Usage on the VM:
    cd ~/rugscan
    WATCHLIST_BOT_TOKEN=... WATCHLIST_CHAT_ID=-100... \\
        python3 -m backend.scripts.test_telegram

Exits 0 on success, 1 on any failure. Never imports anything that touches the
liquidity registry or DexScreener — purely a Telegram credentials check.
"""
from __future__ import annotations

import asyncio
import os
import sys
import time

import httpx

TOKEN = os.environ.get("WATCHLIST_BOT_TOKEN", "").strip()
CHAT_ID = os.environ.get("WATCHLIST_CHAT_ID", "").strip()
API = "https://api.telegram.org/bot{token}/sendMessage"


async def main() -> int:
    if not TOKEN:
        print("[FAIL] WATCHLIST_BOT_TOKEN env var is not set.", file=sys.stderr)
        return 1
    if not CHAT_ID:
        print("[FAIL] WATCHLIST_CHAT_ID env var is not set.", file=sys.stderr)
        return 1

    masked_token = f"{TOKEN[:6]}…{TOKEN[-4:]}" if len(TOKEN) > 12 else "set"
    print(f"[..] Testing bot token {masked_token} -> chat {CHAT_ID}")

    text = (
        "✅ *Watchlist Signals bot smoke test*\n"
        f"Sent at `{time.strftime('%Y-%m-%d %H:%M:%S %Z')}`\n"
        "If you can read this in the dedicated channel, F1 alerts are good to ship."
    )
    payload = {
        "chat_id": CHAT_ID,
        "text": text,
        "parse_mode": "Markdown",
        "disable_notification": True,  # smoke test stays silent
    }
    url = API.format(token=TOKEN)
    try:
        async with httpx.AsyncClient(timeout=10) as client:
            r = await client.post(url, json=payload)
    except Exception as exc:
        print(f"[FAIL] HTTP error contacting Telegram: {exc}", file=sys.stderr)
        return 1

    if r.status_code != 200:
        print(
            f"[FAIL] Telegram HTTP {r.status_code}: {r.text[:300]}",
            file=sys.stderr,
        )
        return 1
    body = r.json()
    if not body.get("ok"):
        print(f"[FAIL] Telegram returned not-ok: {body}", file=sys.stderr)
        return 1
    msg_id = (body.get("result") or {}).get("message_id")
    print(f"[OK] Delivered. message_id={msg_id}")
    print("    Check the Watchlist Signals channel for the test message.")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
