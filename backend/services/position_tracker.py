"""F2 PR-A: Exit signal tracker.

A standalone background loop that:
  1. Lists all open positions every POSITION_POLL_INTERVAL_SEC.
  2. Batches a DexScreener pair lookup so we get fresh price for each.
  3. Computes net-of-fees P&L for each position.
  4. Evaluates triggers in priority order:
        - exit_backstop_25       (any time net P&L <= -25%)
        - exit_t15_hard          (T+15min and net P&L < 0)
        - exit_t60_recheck       (T+60min, always)
        - exit_t5_flat           (T+5min and net P&L < 0)
        - exit_t10_green_move_stop (T+10min and net P&L >= +5%)
  5. For each newly-fired trigger, hands off to
     alert_dispatcher.queue_exit_trigger() which handles 30s consolidation
     + Telegram send + alert_log.

Each trigger is recorded in positions.triggers_fired exactly once (durable
across restarts) so this loop is safe to crash + resume.

Configuration block (single source of truth — tune here, not in callers):
    POSITION_POLL_INTERVAL_SEC = 10
    BACKSTOP_PCT               = -25.0
    T5_FLAT_NET_PCT_THRESHOLD  = 0.0
    T10_GREEN_NET_PCT_THRESHOLD = 5.0
    T15_HARD_NET_PCT_THRESHOLD = 0.0
    T60_RECHECK_ALWAYS         = True
    DEFAULT_FEES_BUFFER_PCT    = 1.5
    REENTRY_GUARD_HOURS        = 4
    MAX_POSITIONS_PER_MINT_24H = 2

The tracker NEVER opens or closes positions itself — those are explicit
user actions through the API. The tracker only fires alerts.
"""
from __future__ import annotations

import asyncio
import logging
import os
import time
from typing import Any, Dict, List, Optional

from services import alert_dispatcher, positions_db

log = logging.getLogger("rugscan.position_tracker")

# ---------------------------------------------------------------------------
# Configuration block (env-overridable for tuning)
# ---------------------------------------------------------------------------
POSITION_POLL_INTERVAL_SEC = float(
    os.environ.get("POSITION_POLL_INTERVAL_SEC", "10")
)
BACKSTOP_PCT = float(os.environ.get("EXIT_BACKSTOP_PCT", "-25.0"))
T5_FLAT_NET_PCT_THRESHOLD = float(os.environ.get("EXIT_T5_FLAT_PCT", "0.0"))
T10_GREEN_NET_PCT_THRESHOLD = float(os.environ.get("EXIT_T10_GREEN_PCT", "5.0"))
T15_HARD_NET_PCT_THRESHOLD = float(os.environ.get("EXIT_T15_HARD_PCT", "0.0"))
T60_RECHECK_ALWAYS = (
    os.environ.get("EXIT_T60_RECHECK_ALWAYS", "true").strip().lower() != "false"
)
DEFAULT_FEES_BUFFER_PCT = float(os.environ.get("DEFAULT_FEES_BUFFER_PCT", "1.5"))
REENTRY_GUARD_HOURS = float(os.environ.get("REENTRY_GUARD_HOURS", "4"))
REENTRY_GUARD_SECONDS = int(REENTRY_GUARD_HOURS * 3600)
MAX_POSITIONS_PER_MINT_24H = int(os.environ.get("MAX_POSITIONS_PER_MINT_24H", "2"))

# Time anchors for the time-based triggers (seconds since entry).
T5_SEC = 5 * 60
T10_SEC = 10 * 60
T15_SEC = 15 * 60
T60_SEC = 60 * 60

# Tolerance window each trigger stays "live" after its anchor — keeps the
# trigger eligible even if a couple of ticks were skipped due to a transient
# RPC outage. After this window the trigger goes stale and is never fired.
# Wide enough to survive a 60s blip; narrow enough that we don't fire
# stale alerts on a position that recovered.
ELIGIBILITY_WINDOW_SEC = 120.0


# ---------------------------------------------------------------------------
# Pure trigger evaluation (no IO) — tested directly.
# ---------------------------------------------------------------------------


def compute_net_pnl_pct(
    entry_price: float, current_price: float, fees_buffer_pct: float
) -> float:
    """Return net P&L percent after subtracting the round-trip fee buffer.

    Example: entry=1.0, current=1.05, fees=1.5  →  5.0 - 1.5 = 3.5%
    """
    if not entry_price or entry_price <= 0:
        return 0.0
    raw_pct = ((float(current_price) - float(entry_price)) / float(entry_price)) * 100.0
    return raw_pct - float(fees_buffer_pct)


def _within_window(elapsed_sec: float, anchor_sec: float) -> bool:
    """True iff we are at-or-past the anchor and within the eligibility window."""
    return anchor_sec <= elapsed_sec <= (anchor_sec + ELIGIBILITY_WINDOW_SEC)


def evaluate_triggers(
    *,
    position: Dict[str, Any],
    current_price: float,
    now: Optional[float] = None,
) -> List[str]:
    """Return the list of trigger IDs that should fire on this tick.

    Filters out triggers already in `position["triggers_fired"]` so the same
    one never re-fires. Caller is responsible for actually dispatching.

    Decision order matches priority — the backstop is checked first so it
    fires immediately on a fast dump even if other clocks would also qualify.
    """
    now = now if now is not None else time.time()
    entry_ts = float(position.get("entry_ts") or now)
    elapsed = max(0.0, now - entry_ts)
    fees = float(position.get("fees_buffer_pct") or DEFAULT_FEES_BUFFER_PCT)
    entry = float(position.get("entry_price") or 0.0)
    net_pct = compute_net_pnl_pct(entry, current_price, fees)
    already_fired = set(position.get("triggers_fired") or [])

    out: List[str] = []

    # 1. Backstop — fires the moment net P&L crosses -25%, regardless of clock.
    if "exit_backstop_25" not in already_fired and net_pct <= BACKSTOP_PCT:
        out.append("exit_backstop_25")

    # 2. T+15 hard exit — still red after 15 min → full exit.
    if (
        "exit_t15_hard" not in already_fired
        and _within_window(elapsed, T15_SEC)
        and net_pct < T15_HARD_NET_PCT_THRESHOLD
    ):
        out.append("exit_t15_hard")

    # 3. T+60 recheck — always fires (T60_RECHECK_ALWAYS=True by default).
    if (
        "exit_t60_recheck" not in already_fired
        and _within_window(elapsed, T60_SEC)
        and T60_RECHECK_ALWAYS
    ):
        out.append("exit_t60_recheck")

    # 4. T+5 flat — not net green at 5min → consider half exit.
    if (
        "exit_t5_flat" not in already_fired
        and _within_window(elapsed, T5_SEC)
        and net_pct < T5_FLAT_NET_PCT_THRESHOLD
    ):
        out.append("exit_t5_flat")

    # 5. T+10 green move-stop — strong runner at 10min → ratchet stop.
    if (
        "exit_t10_green_move_stop" not in already_fired
        and _within_window(elapsed, T10_SEC)
        and net_pct >= T10_GREEN_NET_PCT_THRESHOLD
    ):
        out.append("exit_t10_green_move_stop")

    return out


# ---------------------------------------------------------------------------
# Cap + guard checks (used by server.py before opening a position)
# ---------------------------------------------------------------------------


def can_open_new_position(mint: str, now: Optional[float] = None) -> Dict[str, Any]:
    """Check both the re-entry guard and the 2/24h cap.

    Returns:
        {"ok": True}
      | {"ok": False, "reason": "reentry_guard", "until_ts": <float>}
      | {"ok": False, "reason": "cap_24h", "count": <int>,
         "until_ts": <float>}
    """
    t = now if now is not None else time.time()
    if positions_db.is_reentry_guarded(mint, t):
        until = positions_db.reentry_guard_until(mint)
        return {"ok": False, "reason": "reentry_guard", "until_ts": until}

    since = t - 24 * 3600
    recent = positions_db.list_positions_for_mint(mint, since_ts=since)
    if len(recent) >= MAX_POSITIONS_PER_MINT_24H:
        # Earliest entry in window dictates when the 24h cap clears.
        earliest = min((float(p.get("entry_ts") or t) for p in recent), default=t)
        return {
            "ok": False,
            "reason": "cap_24h",
            "count": len(recent),
            "until_ts": earliest + 24 * 3600,
        }
    return {"ok": True}


# ---------------------------------------------------------------------------
# Price source — DexScreener pair lookup (10s cadence at 5 positions = 30/min)
# ---------------------------------------------------------------------------


async def _fetch_prices_for_open_positions(
    open_positions: List[Dict[str, Any]],
) -> Dict[str, float]:
    """Fetch fresh USD price for each open position's pair address.

    Returns {position_id: current_price}. Uses liquidity_watcher's batched
    DexScreener client so we don't reimplement the pair-lookup HTTP path.
    Positions missing a pair_address (cold-loaded positions where the user
    didn't supply one) are skipped silently — their tracker just won't tick
    until pair_address is filled in.
    """
    # Local import to avoid pulling liquidity_watcher's full surface into the
    # tracker import graph (and to make the tests in test_positions.py able to
    # monkeypatch this without touching liquidity_watcher).
    try:
        from services.liquidity_watcher import _fetch_pairs_batch
    except Exception as exc:  # pragma: no cover - defensive
        log.warning("position_tracker: liquidity_watcher import failed: %s", exc)
        return {}

    pair_to_pids: Dict[str, List[str]] = {}
    for p in open_positions:
        addr = p.get("pair_address")
        if not addr:
            continue
        pair_to_pids.setdefault(addr, []).append(p["id"])

    if not pair_to_pids:
        return {}

    fresh = await _fetch_pairs_batch(list(pair_to_pids.keys()))
    out: Dict[str, float] = {}
    for addr, pair in fresh.items():
        price = _extract_price_usd(pair)
        if price is None:
            continue
        for pid in pair_to_pids.get(addr, []):
            out[pid] = price
    return out


def _extract_price_usd(pair: Dict[str, Any]) -> Optional[float]:
    if not pair:
        return None
    p = pair.get("priceUsd")
    try:
        return float(p) if p is not None else None
    except (TypeError, ValueError):
        return None


# ---------------------------------------------------------------------------
# Tick
# ---------------------------------------------------------------------------


async def tick_once() -> Dict[str, Any]:
    """Run one evaluation pass over all open positions. Returns a summary
    dict useful for tests and the /api/positions/_diag endpoint."""
    now = time.time()
    open_positions = positions_db.list_open_positions()
    if not open_positions:
        return {"open_positions": 0, "triggers_fired": 0}

    prices = await _fetch_prices_for_open_positions(open_positions)

    triggers_fired = 0
    for pos in open_positions:
        current = prices.get(pos["id"])
        if current is None:
            continue
        fired = evaluate_triggers(position=pos, current_price=current, now=now)
        if not fired:
            continue
        elapsed = now - float(pos.get("entry_ts") or now)
        fees = float(pos.get("fees_buffer_pct") or DEFAULT_FEES_BUFFER_PCT)
        net_pct = compute_net_pnl_pct(
            float(pos.get("entry_price") or 0.0), current, fees
        )
        ctx = {
            "current_price": current,
            "pnl_pct_net": net_pct,
            "elapsed_sec": elapsed,
        }
        for tid in fired:
            try:
                await alert_dispatcher.queue_exit_trigger(
                    position=pos, trigger_id=tid, context=ctx,
                )
                triggers_fired += 1
            except Exception as exc:
                log.warning(
                    "queue_exit_trigger failed pos=%s trigger=%s: %s",
                    pos.get("id"), tid, exc,
                )
    return {
        "open_positions": len(open_positions),
        "priced": len(prices),
        "triggers_fired": triggers_fired,
    }


# ---------------------------------------------------------------------------
# Background loop
# ---------------------------------------------------------------------------


_tracker_task: Optional[asyncio.Task] = None


async def _tracker_loop() -> None:
    log.info(
        "position tracker loop starting (interval=%.1fs, backstop=%.1f%%)",
        POSITION_POLL_INTERVAL_SEC, BACKSTOP_PCT,
    )
    while True:
        try:
            await tick_once()
        except Exception as exc:
            log.exception("position tracker tick failed: %s", exc)
        await asyncio.sleep(POSITION_POLL_INTERVAL_SEC)


def start_background_tracker() -> None:
    """Spawn the background loop. Idempotent."""
    global _tracker_task
    if _tracker_task and not _tracker_task.done():
        return
    loop = asyncio.get_event_loop()
    _tracker_task = loop.create_task(_tracker_loop(), name="position-tracker")
    log.info("position tracker background task scheduled")
