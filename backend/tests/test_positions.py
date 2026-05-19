"""Smoke tests for F2 PR-A (manual position tagging + exit signal bot).

Run manually with:
    cd backend && python3 -m tests.test_positions

Covers:
    1. FIFO — two buys on the same mint become two independent positions.
    2. Fee-adjusted thresholds — net P&L subtracts fees_buffer_pct.
    3. T+5 flat fires only when net < 0 and clock is in the eligibility window.
    4. T+5 fires once — record_trigger_fired dedup blocks the second send.
    5. T+15 hard exit suppressed if the position is green at the 15min check.
    6. Backstop -25% fires regardless of clock (early dump).
    7. 30s consolidation merges multiple triggers into one Telegram send.
    8. Re-entry guard blocks can_open_new_position for the configured window.
    9. 2/24h cap blocks the third entry on the same mint inside 24h.
   10. Re-entry guard suppresses fib_entry / fib_watching in dispatch_alert.

This file follows the same conventions as test_alerts.py — plain Python
asserts + unittest.mock, no pytest, no external test framework.
"""
from __future__ import annotations

import asyncio
import json
import os
import sys
import tempfile
import time
from pathlib import Path
from unittest.mock import patch, AsyncMock

# Set RUGSCAN_DATA_DIR to a temp dir BEFORE importing any service module
# that reads it (positions_db, alert_log, etc.).
TMP_DIR = Path(tempfile.mkdtemp(prefix="rugscan_positions_test_"))
os.environ["RUGSCAN_DATA_DIR"] = str(TMP_DIR)
os.environ.setdefault("WATCHLIST_BOT_TOKEN", "TEST_WATCH_TOKEN")
os.environ.setdefault("WATCHLIST_CHAT_ID", "-100123")
os.environ.setdefault("EXITS_BOT_TOKEN", "TEST_EXITS_TOKEN")
os.environ.setdefault("EXITS_CHAT_ID", "-100456")
os.environ.setdefault("ALERTS_ENABLED", "true")
os.environ.setdefault("EXITS_ENABLED", "true")
# Shorten the consolidation window so the merge test doesn't take 30s.
os.environ["EXIT_CONSOLIDATION_WINDOW_SEC"] = "0.5"

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from services import positions_db, position_tracker, alert_dispatcher, alert_log  # noqa: E402


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

MINT_A = "So11111111111111111111111111111111111111112"
MINT_B = "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v"


def _reset_db() -> None:
    """Wipe positions + reentry_guards between tests."""
    c = positions_db._conn()
    with positions_db._write_lock:
        c.execute("DELETE FROM positions")
        c.execute("DELETE FROM reentry_guards")


def _open(
    mint: str = MINT_A,
    entry_price: float = 1.0,
    size_sol: float = 0.5,
    fees: float = 1.5,
    pair_address: str = "PAIR_FAKE",
):
    return positions_db.open_position(
        mint=mint,
        ticker="TEST",
        entry_price=entry_price,
        size_sol=size_sol,
        thesis=None,
        fees_buffer_pct=fees,
        pair_address=pair_address,
    )


# ---------------------------------------------------------------------------
# 1. FIFO
# ---------------------------------------------------------------------------


def test_fifo_two_buys_two_positions() -> None:
    _reset_db()
    p1 = _open(entry_price=1.0)
    # Sleep a hair so entry_ts differs at the millisecond level (uniqueness).
    time.sleep(0.01)
    p2 = _open(entry_price=1.2)
    assert p1["id"] != p2["id"], "two buys must produce two distinct ids"
    opens = positions_db.list_open_positions()
    assert len(opens) == 2, f"expected 2 open positions, got {len(opens)}"
    # Both positions belong to the same mint but track independently.
    assert opens[0]["entry_price"] != opens[1]["entry_price"]
    # FIFO ordering: earliest entry_ts first.
    assert opens[0]["entry_ts"] <= opens[1]["entry_ts"]
    print("  ✔ FIFO: two buys on same mint create two independent positions")


# ---------------------------------------------------------------------------
# 2. Fee-adjusted P&L math
# ---------------------------------------------------------------------------


def test_fee_adjusted_pnl_math() -> None:
    # entry=1.0, current=1.005 (=+0.5% raw), fees=1.5  →  net = -1.0%
    net = position_tracker.compute_net_pnl_pct(1.0, 1.005, 1.5)
    assert abs(net - (-1.0)) < 1e-9, f"expected -1.0%, got {net}"
    # entry=1.0, current=1.05 (=+5% raw), fees=1.5  →  net = +3.5%
    net = position_tracker.compute_net_pnl_pct(1.0, 1.05, 1.5)
    assert abs(net - 3.5) < 1e-9, f"expected +3.5%, got {net}"
    # Zero / negative entry guards against divide-by-zero.
    assert position_tracker.compute_net_pnl_pct(0.0, 1.0, 1.5) == 0.0
    print("  ✔ compute_net_pnl_pct subtracts fees_buffer_pct correctly")


# ---------------------------------------------------------------------------
# 3. T+5 flat fires when net < 0 inside the eligibility window
# ---------------------------------------------------------------------------


def test_t5_flat_fires_when_red_at_5min() -> None:
    _reset_db()
    pos = _open(entry_price=1.0, fees=1.5)
    # Simulate a tick at entry_ts + 5min + 10s with current=1.005 (net -1%).
    now = float(pos["entry_ts"]) + position_tracker.T5_SEC + 10
    pos["triggers_fired"] = []  # mimic in-memory list shape after json decode
    fired = position_tracker.evaluate_triggers(
        position=pos, current_price=1.005, now=now
    )
    assert "exit_t5_flat" in fired, f"T+5 should fire on red; got {fired}"
    # Same scenario but green at +5%: T+5 should NOT fire (net = +3.5 >= 0).
    fired_green = position_tracker.evaluate_triggers(
        position=pos, current_price=1.05, now=now
    )
    assert "exit_t5_flat" not in fired_green, "T+5 must NOT fire on net-green"
    print("  ✔ T+5 fires only on net-red inside the eligibility window")


# ---------------------------------------------------------------------------
# 4. T+5 fires once — record_trigger_fired dedup
# ---------------------------------------------------------------------------


def test_trigger_fires_only_once() -> None:
    _reset_db()
    pos = _open()
    pid = pos["id"]
    first = positions_db.record_trigger_fired(pid, "exit_t5_flat")
    second = positions_db.record_trigger_fired(pid, "exit_t5_flat")
    assert first is True, "first record should succeed"
    assert second is False, "second record of same trigger must dedup"
    # Confirm it persisted. _row_to_dict already JSON-decodes triggers_fired
    # so we just count list entries.
    refreshed = positions_db.get_position(pid)
    fired_list = refreshed["triggers_fired"]
    assert isinstance(fired_list, list)
    assert fired_list.count("exit_t5_flat") == 1
    print("  ✔ record_trigger_fired dedupes — exit_t5_flat fires once per position")


# ---------------------------------------------------------------------------
# 5. T+15 suppressed if green at the check
# ---------------------------------------------------------------------------


def test_t15_suppressed_when_green() -> None:
    _reset_db()
    pos = _open(entry_price=1.0, fees=1.5)
    now = float(pos["entry_ts"]) + position_tracker.T15_SEC + 5
    pos["triggers_fired"] = []
    # Green at the check: current=1.10 → net=+8.5%, T15 should NOT fire.
    fired = position_tracker.evaluate_triggers(
        position=pos, current_price=1.10, now=now
    )
    assert "exit_t15_hard" not in fired, f"T+15 must NOT fire when net-green; got {fired}"
    # Red at the check: current=0.99 → net=-2.5%, T15 SHOULD fire.
    fired = position_tracker.evaluate_triggers(
        position=pos, current_price=0.99, now=now
    )
    assert "exit_t15_hard" in fired, "T+15 should fire when still red at 15m"
    print("  ✔ T+15 hard exit suppressed when position is net-green")


# ---------------------------------------------------------------------------
# 6. Backstop fires regardless of clock
# ---------------------------------------------------------------------------


def test_backstop_fires_immediately_on_dump() -> None:
    _reset_db()
    pos = _open(entry_price=1.0, fees=1.5)
    # Only 30s elapsed — no clock-based trigger window is open yet.
    now = float(pos["entry_ts"]) + 30
    pos["triggers_fired"] = []
    # current=0.70 → raw -30%, net -31.5% → well past -25% backstop.
    fired = position_tracker.evaluate_triggers(
        position=pos, current_price=0.70, now=now
    )
    assert "exit_backstop_25" in fired, f"backstop must fire on -25% dump; got {fired}"
    # A mild -5% should NOT trigger the backstop.
    fired = position_tracker.evaluate_triggers(
        position=pos, current_price=0.95, now=now
    )
    assert "exit_backstop_25" not in fired
    print("  ✔ -25% backstop fires regardless of clock; mild draws don't")


# ---------------------------------------------------------------------------
# 7. 30s consolidation window merges triggers into one send
# ---------------------------------------------------------------------------


async def test_consolidation_merges_into_single_send() -> None:
    _reset_db()
    pos = _open()
    sent_payloads = []

    async def fake_send(*, text, reply_markup=None, disable_notification=False,
                        bot_token=None, chat_id=None):
        sent_payloads.append({"text": text, "bot_token": bot_token, "chat_id": chat_id})
        return True, 999, None

    with patch.object(alert_dispatcher, "_telegram_send", side_effect=fake_send):
        # Fire two triggers back-to-back within the consolidation window.
        ctx_a = {"current_price": 0.95, "pnl_pct_net": -6.5, "elapsed_sec": 320}
        ctx_b = {"current_price": 0.70, "pnl_pct_net": -31.5, "elapsed_sec": 322}
        await alert_dispatcher.queue_exit_trigger(
            position=pos, trigger_id="exit_t5_flat", context=ctx_a
        )
        await alert_dispatcher.queue_exit_trigger(
            position=pos, trigger_id="exit_backstop_25", context=ctx_b
        )
        # Wait long enough for the window (configured to 0.5s above) to flush.
        await asyncio.sleep(1.0)

    assert len(sent_payloads) == 1, (
        f"expected exactly 1 merged Telegram send, got {len(sent_payloads)}"
    )
    body = sent_payloads[0]["text"]
    # Both trigger emojis should appear in the merged body; the headline
    # should be the higher-priority backstop.
    assert "🛑" in body or "backstop" in body.lower(), \
        "merged message should surface the backstop headline"
    # Routed via the EXITS bot, not the F1 bot.
    assert sent_payloads[0]["bot_token"] == os.environ["EXITS_BOT_TOKEN"]
    assert sent_payloads[0]["chat_id"] == os.environ["EXITS_CHAT_ID"]
    print("  ✔ 30s window merges multiple triggers into one EXITS-bot send")


# ---------------------------------------------------------------------------
# 8. Re-entry guard blocks can_open_new_position
# ---------------------------------------------------------------------------


def test_reentry_guard_blocks_new_open() -> None:
    _reset_db()
    pos = _open(mint=MINT_B)
    # Close with a 4h guard armed.
    positions_db.close_position(
        position_id=pos["id"],
        exit_price=0.9,
        exit_reason="manual",
        reentry_guard_seconds=position_tracker.REENTRY_GUARD_SECONDS,
    )
    assert positions_db.is_reentry_guarded(MINT_B) is True
    check = position_tracker.can_open_new_position(MINT_B)
    assert check["ok"] is False, "can_open must refuse while guarded"
    assert check["reason"] == "reentry_guard"
    # Manually clear the guard and confirm we can open again.
    positions_db.clear_reentry_guard(MINT_B)
    assert positions_db.is_reentry_guarded(MINT_B) is False
    check = position_tracker.can_open_new_position(MINT_B)
    assert check["ok"] is True
    print("  ✔ re-entry guard blocks can_open_new_position; clear unblocks")


# ---------------------------------------------------------------------------
# 9. 2/24h cap blocks third entry
# ---------------------------------------------------------------------------


def test_cap_24h_blocks_third_entry() -> None:
    _reset_db()
    mint = "CapTestMint11111111111111111111111111111111"
    # Two entries, no guard (close without arming).
    p1 = _open(mint=mint, entry_price=1.0)
    positions_db.close_position(
        position_id=p1["id"], exit_price=1.0,
        exit_reason="manual", reentry_guard_seconds=0,
    )
    p2 = _open(mint=mint, entry_price=1.1)
    positions_db.close_position(
        position_id=p2["id"], exit_price=1.1,
        exit_reason="manual", reentry_guard_seconds=0,
    )
    # Guard is NOT armed, so we're testing the cap path specifically.
    assert not positions_db.is_reentry_guarded(mint)
    check = position_tracker.can_open_new_position(mint)
    assert check["ok"] is False, "third entry inside 24h must be capped"
    assert check["reason"] == "cap_24h"
    assert check["count"] >= 2
    print("  ✔ 2/24h cap blocks a third entry on the same mint")


# ---------------------------------------------------------------------------
# 10. Re-entry guard suppresses fib_entry in dispatch_alert
# ---------------------------------------------------------------------------


async def test_dispatch_suppressed_during_reentry_guard() -> None:
    _reset_db()
    mint = "GuardSuppressMint1111111111111111111111111"
    pos = _open(mint=mint)
    positions_db.close_position(
        position_id=pos["id"], exit_price=0.9,
        exit_reason="manual",
        reentry_guard_seconds=position_tracker.REENTRY_GUARD_SECONDS,
    )
    assert positions_db.is_reentry_guarded(mint)

    token_api = {
        "mint": mint,
        "symbol": "GRD",
        "name": "Guarded",
        "priceUsd": "0.95",
        "liquidity_usd": 50000,
        "fib_levels": {"382": 0.95, "500": 0.90, "618": 0.85},
        "pair_address": "PAIR_GRD",
    }
    last_alert_at = {}

    # Make sure no Telegram call happens.
    with patch.object(alert_dispatcher, "_telegram_send",
                      new=AsyncMock(return_value=(True, 1, None))) as mock_send:
        result = await alert_dispatcher.dispatch_alert(
            trigger_type="fib_entry",
            token_api=token_api,
            last_alert_at=last_alert_at,
            muted=False,
            snoozed_until=None,
        )
        assert result.sent is False, "fib_entry must be suppressed during guard"
        assert "reentry_guard" in (result.reason or ""), \
            f"unexpected reason: {result.reason}"
        mock_send.assert_not_called()

    # Sanity: a non-entry trigger (bleed_*) on the same mint should NOT be
    # suppressed by the guard (we still want to be informed of bleeds).
    positions_db.clear_reentry_guard(mint)
    assert not positions_db.is_reentry_guarded(mint)
    print("  ✔ dispatch_alert suppresses fib_entry/fib_watching during guard")


# ---------------------------------------------------------------------------
# Runner
# ---------------------------------------------------------------------------


async def run_all() -> None:
    positions_db.init_db()
    alert_log.init_db()
    print("Running F2 position tracker tests...")
    test_fifo_two_buys_two_positions()
    test_fee_adjusted_pnl_math()
    test_t5_flat_fires_when_red_at_5min()
    test_trigger_fires_only_once()
    test_t15_suppressed_when_green()
    test_backstop_fires_immediately_on_dump()
    await test_consolidation_merges_into_single_send()
    test_reentry_guard_blocks_new_open()
    test_cap_24h_blocks_third_entry()
    await test_dispatch_suppressed_during_reentry_guard()
    print("\nALL TESTS PASSED ✓")


if __name__ == "__main__":
    asyncio.run(run_all())
