"""Smoke tests for F1 (watchlist Telegram alerts).

Run manually with:
    cd backend && python3 -m tests.test_alerts

Covers:
    1. Per-mint cooldown blocks repeats within window.
    2. Mute drops alerts silently.
    3. Snooze drops alerts until expiry.
    4. Schema validation rejects malformed payloads.
    5. Alert log records both success and failure paths.
    6. Persisted last_entry_signal_ts + levels_crossed survive a
       to_persist/from_persist round-trip.

This file intentionally has no external test-framework dependency. It uses
asyncio.run() + plain assert statements, and a tiny mock for httpx so
nothing actually hits Telegram.
"""
from __future__ import annotations

import asyncio
import os
import sys
import tempfile
import time
import uuid
from pathlib import Path
from unittest.mock import patch, AsyncMock, MagicMock

# Set RUGSCAN_DATA_DIR to a temp dir before importing modules that read it.
TMP_DIR = Path(tempfile.mkdtemp(prefix="rugscan_test_"))
os.environ["RUGSCAN_DATA_DIR"] = str(TMP_DIR)
os.environ.setdefault("WATCHLIST_BOT_TOKEN", "TEST_TOKEN")
os.environ.setdefault("WATCHLIST_CHAT_ID", "-100123")
os.environ.setdefault("WATCHLIST_ALERT_COOLDOWN_SECONDS", "900")
os.environ.setdefault("ALERTS_ENABLED", "true")

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from services import alert_dispatcher, alert_log  # noqa: E402
from services.liquidity_watcher import WatchedToken  # noqa: E402


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def make_token_api(mint="So11111111111111111111111111111111111111112", symbol="TEST"):
    return {
        "mint": mint,
        "symbol": symbol,
        "name": "Test Token",
        "pair_address": "PairAddr1111111111111111111111111111111111",
        "dex_id": "raydium",
        "liquidity": {
            "current_usd": 12345.0,
            "baseline_usd": 50000.0,
            "delta_from_baseline_pct": -75.0,
        },
        "fib": {
            "signal": "entry",
            "swing_low": 1.0,
            "swing_high": 1.5,
            "samples": [{"ts": time.time(), "price": 1.22}],
            "reason": "Strict-mode confirmation passed.",
        },
        "reason": "Down hard.",
    }


class FakeResp:
    def __init__(self, status_code=200, json_body=None, text="", headers=None):
        self.status_code = status_code
        self._json = json_body or {"ok": True, "result": {"message_id": 42}}
        self.text = text
        self.headers = headers or {}

    def json(self):
        return self._json


class FakeClient:
    def __init__(self, resp: FakeResp):
        self.resp = resp
        self.calls = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return None

    async def post(self, url, json=None):
        self.calls.append((url, json))
        return self.resp


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------


async def test_cooldown_blocks_repeat():
    tok = make_token_api()
    last_alert_at = {}
    fake = FakeClient(FakeResp())
    with patch("services.alert_dispatcher.httpx.AsyncClient", return_value=fake):
        r1 = await alert_dispatcher.dispatch_alert(
            trigger_type="fib_entry",
            token_api=tok,
            last_alert_at=last_alert_at,
            muted=False,
            snoozed_until=None,
        )
        assert r1.sent, f"first alert should send: {r1.reason}"
        # Second immediately after — should be blocked by cooldown.
        r2 = await alert_dispatcher.dispatch_alert(
            trigger_type="fib_entry",
            token_api=tok,
            last_alert_at=last_alert_at,
            muted=False,
            snoozed_until=None,
        )
        assert not r2.sent, "cooldown should block second alert"
        assert "cooldown" in r2.reason, r2.reason
    print("  ✔ cooldown blocks repeat")


async def test_mute_silently_drops():
    fake = FakeClient(FakeResp())
    with patch("services.alert_dispatcher.httpx.AsyncClient", return_value=fake):
        r = await alert_dispatcher.dispatch_alert(
            trigger_type="bleed_critical",
            token_api=make_token_api(),
            last_alert_at={},
            muted=True,
            snoozed_until=None,
        )
        assert not r.sent
        assert "muted" in r.reason
        assert fake.calls == [], "muted mint must not POST to Telegram"
    print("  ✔ mute silently drops")


async def test_snooze_future_drops():
    fake = FakeClient(FakeResp())
    with patch("services.alert_dispatcher.httpx.AsyncClient", return_value=fake):
        r = await alert_dispatcher.dispatch_alert(
            trigger_type="fib_entry",
            token_api=make_token_api(),
            last_alert_at={},
            muted=False,
            snoozed_until=time.time() + 3600,
        )
        assert not r.sent
        assert "snoozed" in r.reason
    print("  ✔ snooze drops alert")


async def test_snooze_past_allows():
    fake = FakeClient(FakeResp())
    with patch("services.alert_dispatcher.httpx.AsyncClient", return_value=fake):
        r = await alert_dispatcher.dispatch_alert(
            trigger_type="fib_entry",
            token_api=make_token_api(),
            last_alert_at={},
            muted=False,
            snoozed_until=time.time() - 3600,  # expired
        )
        assert r.sent, r.reason
    print("  ✔ expired snooze allows")


async def test_severity_silent_passes_disable_notification():
    # Only bleed_watch remains silent after the 2026-05-19 policy change.
    fake = FakeClient(FakeResp())
    with patch("services.alert_dispatcher.httpx.AsyncClient", return_value=fake):
        await alert_dispatcher.dispatch_alert(
            trigger_type="bleed_watch",
            token_api=make_token_api(),
            last_alert_at={},
            muted=False,
            snoozed_until=None,
        )
        assert fake.calls, "should have posted to telegram"
        body = fake.calls[0][1]
        assert body["disable_notification"] is True, (
            "silent severity must set disable_notification=True"
        )
    print("  ✔ silent severity → disable_notification=True (bleed_watch)")


async def test_severity_push_does_not_disable():
    # Every trigger that should ping the user: bleed_bleeding (user override),
    # the two Fib signals promoted on 2026-05-19, and the always-push tier.
    push_triggers = [
        "bleed_bleeding",
        "bleed_critical",
        "bleed_dead",
        "fib_entry",
        "fib_watching",      # promoted 2026-05-19
        "fib_invalidated",   # promoted 2026-05-19
    ]
    for trig in push_triggers:
        fake = FakeClient(FakeResp())
        extra = {}
        if trig == "fib_watching":
            extra = {"fib_level": "500_618"}
        elif trig == "fib_invalidated":
            extra = {"invalidation_kind": "swing_break"}
        with patch("services.alert_dispatcher.httpx.AsyncClient", return_value=fake):
            await alert_dispatcher.dispatch_alert(
                trigger_type=trig,
                token_api=make_token_api(),
                last_alert_at={},
                muted=False,
                snoozed_until=None,
                extra=extra,
            )
            assert fake.calls, f"{trig} should have posted to telegram"
            body = fake.calls[0][1]
            assert body["disable_notification"] is False, (
                f"{trig} must NOT silence (push severity)"
            )
            assert body["parse_mode"] == "HTML", (
                f"{trig} should use HTML parse_mode (Markdown is fragile)"
            )
    print("  ✔ push severity → disable_notification=False for all push triggers")


async def test_alert_log_records_failure():
    # Force a 500 response so we record sent_ok=0.
    fake = FakeClient(FakeResp(status_code=500, text="boom"))
    last_alert_at = {}
    with patch("services.alert_dispatcher.httpx.AsyncClient", return_value=fake), \
         patch("services.alert_dispatcher.asyncio.sleep", new=AsyncMock()):
        before = len(alert_log.recent(limit=999))
        r = await alert_dispatcher.dispatch_alert(
            trigger_type="bleed_dead",
            token_api=make_token_api(mint="A" * 32),
            last_alert_at=last_alert_at,
            muted=False,
            snoozed_until=None,
        )
        assert not r.sent
        after = alert_log.recent(limit=999)
        assert len(after) == before + 1, "failure must still be journaled"
        assert after[0]["sent_ok"] == 0
        assert "500" in (after[0].get("error") or "")
    print("  ✔ failed sends are still logged")


async def test_schema_validation_rejects_malformed():
    # Pass a token_api missing the mint — _build_payload will fail validation.
    fake = FakeClient(FakeResp())
    with patch("services.alert_dispatcher.httpx.AsyncClient", return_value=fake):
        r = await alert_dispatcher.dispatch_alert(
            trigger_type="fib_entry",
            token_api={},  # no mint, no symbol, no fib
            last_alert_at={},
            muted=False,
            snoozed_until=None,
        )
        assert not r.sent
        assert "schema" in r.reason
        assert fake.calls == [], "malformed payload must not POST to telegram"
    print("  ✔ schema validation rejects malformed payloads")


async def test_html_escapes_problematic_ticker():
    """Tokens with `_`, `*`, `<` etc in their symbol used to blow up Telegram's
    Markdown parser (HTTP 400 "can't parse entities"). HTML mode + html_escape
    must keep these inert."""
    api = make_token_api()
    api["symbol"] = "FOO_BAR<*odd*>"  # nasty mix of markdown + html chars
    fake = FakeClient(FakeResp())
    with patch("services.alert_dispatcher.httpx.AsyncClient", return_value=fake):
        r = await alert_dispatcher.dispatch_alert(
            trigger_type="fib_watching",
            token_api=api,
            last_alert_at={},
            muted=False,
            snoozed_until=None,
            extra={"fib_level": "500_618"},
        )
        assert r.sent, r.reason
        body = fake.calls[0][1]
        text = body["text"]
        # Body must contain the escaped form, not the raw < that would
        # become an unintended HTML tag.
        assert "&lt;" in text and "&gt;" in text, (
            "unescaped < or > leaked into Telegram body \u2014 will 400 again"
        )
        assert "<*odd*>" not in text, "raw HTML angle brackets must not appear"
    print("  \u2714 HTML escaping keeps ticker with _ * < > safe")


async def test_fib_invalidated_carries_kind_through():
    """Make sure the analyzer's invalidation_kind reaches the alert body."""
    fake = FakeClient(FakeResp())
    with patch("services.alert_dispatcher.httpx.AsyncClient", return_value=fake):
        r = await alert_dispatcher.dispatch_alert(
            trigger_type="fib_invalidated",
            token_api=make_token_api(),
            last_alert_at={},
            muted=False,
            snoozed_until=None,
            extra={"invalidation_kind": "swing_break"},
        )
        assert r.sent, r.reason
        text = fake.calls[0][1]["text"]
        assert "100%" in text and "swing-low" in text, (
            "swing_break invalidation must explain the 100% break in the body"
        )
        assert "swing broken" in text, "title should mention swing broken"
    print("  \u2714 fib_invalidated body explains the classified kind")


def test_persist_round_trip_preserves_alert_state():
    pair = {
        "pairAddress": "Pair123",
        "dexId": "raydium",
        "baseToken": {"symbol": "TST", "name": "Test"},
        "liquidity": {"usd": 50000, "base": 1000, "quote": 10},
        "priceUsd": "1.5",
    }
    tok = WatchedToken("So11111111111111111111111111111111111111112", pair, track_fib=True)
    tok.last_entry_signal_ts = 1234567890.0
    tok.levels_crossed_this_swing.add("500_618")
    tok.last_alert_at = {"fib_entry": 1234567000.0}
    tok.snoozed_until = 1234599999.0
    tok.muted = True
    persisted = tok.to_persist()
    rehydrated = WatchedToken.from_persist(persisted)
    assert rehydrated.last_entry_signal_ts == 1234567890.0
    assert "500_618" in rehydrated.levels_crossed_this_swing
    assert rehydrated.last_alert_at.get("fib_entry") == 1234567000.0
    assert rehydrated.snoozed_until == 1234599999.0
    assert rehydrated.muted is True
    assert rehydrated.track_fib is True
    print("  ✔ persistence round-trip preserves all alert dedupe state")


async def run_all():
    alert_log.init_db()
    print("Running F1 alert tests...")
    await test_cooldown_blocks_repeat()
    await test_mute_silently_drops()
    await test_snooze_future_drops()
    await test_snooze_past_allows()
    await test_severity_silent_passes_disable_notification()
    await test_severity_push_does_not_disable()
    await test_alert_log_records_failure()
    await test_schema_validation_rejects_malformed()
    await test_html_escapes_problematic_ticker()
    await test_fib_invalidated_carries_kind_through()
    test_persist_round_trip_preserves_alert_state()
    print("\nALL TESTS PASSED ✓")


if __name__ == "__main__":
    asyncio.run(run_all())
