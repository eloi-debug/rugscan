"""Fibonacci retracement entry-signal engine.

Given a rolling time series of (price, buy_volume_usd, sell_volume_usd)
samples for a single token, this module identifies an impulse-up leg,
projects classical Fib levels (38.2 / 50 / 61.8 / 78.6%), and tracks a
finite-state machine that fires an `entry` signal only when the textbook
'golden ratio' setup is satisfied:

    impulse_up  →  pullback  →  in_zone (50–61.8%)  →  entry
                                          │
                                          └─►  invalidated (price < 78.6%)

Strict-mode entry requires three conditions in sequence:
  1. Price has entered the 50%–61.8% retracement band.
  2. Sell volume is *decreasing* across the last few pullback samples.
  3. Latest sample shows a green tick (price up vs previous) *and*
     buy volume increasing.

This module is pure (no I/O), so it's easy to unit-test. The watcher
calls `analyze()` on every tick for tokens that have opted into Fib
tracking via the `track_fib` flag.

Assumptions about input:
- Samples arrive in chronological order.
- buy_vol_usd / sell_vol_usd are approximate USD splits derived from
  DexScreener's 5-minute volume and buy/sell tx counts. They are noisy
  but directionally correct, which is all we need for trend detection.
"""
from __future__ import annotations

from typing import Any, Dict, List, Optional, Tuple

# Lookback window (number of recent samples we scan for swing low/high).
DEFAULT_LOOKBACK = 30

# Fibonacci ratios. These are the canonical retracement levels.
FIB_RATIOS: Dict[str, float] = {
    "fib_382": 0.382,
    "fib_500": 0.500,
    "fib_618": 0.618,
    "fib_786": 0.786,
}

# An impulse below this magnitude is treated as a "failed swing" — a Fib
# drawn on too-small a leg, typical of ranging markets. This is the bar
# between "healthy retrace setup" and "don't trust the levels".
FAILED_SWING_IMPULSE_PCT = 8.0

# Minimum impulse magnitude to draw a swing / register an entry at all.
# Must be >= FAILED_SWING_IMPULSE_PCT: an impulse in the old 5–8% band passed
# this entry gate and was then retroactively labeled a `failed_swing` on
# invalidation, emitting a self-contradictory entry+failed-swing pair. Pinning
# the entry gate to the failed-swing threshold guarantees any leg long enough
# to act on is also long enough to trust.
MIN_IMPULSE_PCT = FAILED_SWING_IMPULSE_PCT

# How many of the most recent samples we evaluate as the "pullback" leg
# when checking volume confirmation.
VOLUME_CONFIRMATION_TICKS = 3

# Sell volume must decline by at least this percent across the pullback
# samples for strict-mode confirmation.
MIN_SELL_VOLUME_DECLINE_PCT = 30.0

# Buy volume must rise by at least this percent on the latest sample
# vs the immediately prior one for strict-mode confirmation.
MIN_BUY_VOLUME_INCREASE_PCT = 10.0


# ---------------------------------------------------------------------------
# Swing detection
# ---------------------------------------------------------------------------


def _find_swing(samples: List[Dict[str, float]]) -> Optional[Tuple[int, int]]:
    """Find the (swing_low_idx, swing_high_idx) inside `samples` such that
    swing_low precedes swing_high (i.e. an impulse-up leg).

    Algorithm: pick the global low; then pick the highest sample that
    occurs *after* that low. If there's no high after the low, returns
    None.

    This is intentionally simple — it's the same idea most traders use
    on a chart: 'find the most recent meaningful low, then the highest
    candle after it'. It naturally resets when a new low forms.
    """
    if len(samples) < 4:
        return None
    # Index of lowest price.
    low_idx = min(range(len(samples)), key=lambda i: samples[i]["price"])
    # Highest price strictly *after* the low.
    post = samples[low_idx + 1:]
    if not post:
        return None
    high_offset = max(range(len(post)), key=lambda i: post[i]["price"])
    high_idx = low_idx + 1 + high_offset
    return low_idx, high_idx


def _impulse_pct(samples: List[Dict[str, float]], lo: int, hi: int) -> float:
    """Return the impulse leg magnitude as a percentage."""
    p_lo = samples[lo]["price"]
    p_hi = samples[hi]["price"]
    if p_lo <= 0:
        return 0.0
    return (p_hi - p_lo) / p_lo * 100.0


# ---------------------------------------------------------------------------
# Volume helpers
# ---------------------------------------------------------------------------


def _trend_pct(values: List[float]) -> float:
    """Percentage change between the first and last value in `values`.
    Negative means declining."""
    if len(values) < 2:
        return 0.0
    first = values[0]
    last = values[-1]
    if first <= 0:
        return 0.0
    return (last - first) / first * 100.0


def _sell_volume_declining(samples: List[Dict[str, float]]) -> Tuple[bool, float]:
    """True if sell volume has dropped meaningfully across the pullback."""
    tail = samples[-VOLUME_CONFIRMATION_TICKS:]
    if len(tail) < 2:
        return False, 0.0
    sells = [s.get("sell_vol_usd") or 0.0 for s in tail]
    change = _trend_pct(sells)
    return change <= -MIN_SELL_VOLUME_DECLINE_PCT, change


def _buy_volume_increasing(samples: List[Dict[str, float]]) -> Tuple[bool, float]:
    """True if buy volume on the latest sample is meaningfully higher
    than the prior sample."""
    if len(samples) < 2:
        return False, 0.0
    prev = samples[-2].get("buy_vol_usd") or 0.0
    curr = samples[-1].get("buy_vol_usd") or 0.0
    if prev <= 0:
        # If there was no measurable buy volume before, treat any non-zero
        # current buy volume as confirmation.
        return curr > 0.0, 100.0 if curr > 0.0 else 0.0
    change = (curr - prev) / prev * 100.0
    return change >= MIN_BUY_VOLUME_INCREASE_PCT, change


# ---------------------------------------------------------------------------
# Main analyzer
# ---------------------------------------------------------------------------


def analyze(
    samples: List[Dict[str, float]],
    previous_state: Optional[Dict[str, Any]] = None,
    lookback: int = DEFAULT_LOOKBACK,
) -> Dict[str, Any]:
    """Run Fibonacci analysis on a price/volume series.

    Parameters
    ----------
    samples: list of dicts in chronological order, each with keys:
        ts (float seconds), price (float), buy_vol_usd (float),
        sell_vol_usd (float).
    previous_state: the result of the previous call for this token.
        Used to enforce dedupe: once we fire `entry`, we don't fire
        again until a new swing forms (i.e. a new higher high).
    lookback: how many recent samples to scan for the swing.

    Returns a dict shaped like:
      {
        "signal":          "none" | "watching_zone" | "entry" | "invalidated",
        "state":           "idle" | "impulse_up" | "pullback" | "in_zone" |
                            "entry_fired" | "invalidated",
        "reason":          short human description of the latest transition,
        "swing_low":       price at swing low (or None),
        "swing_high":      price at swing high (or None),
        "swing_low_ts":    timestamp of swing low (or None),
        "swing_high_ts":   timestamp of swing high (or None),
        "impulse_pct":     impulse magnitude % (or None),
        "levels":          {"fib_382": price, "fib_500": price,
                             "fib_618": price, "fib_786": price} | None,
        "current_zone":    "above_382" | "382_500" | "500_618" |
                            "618_786" | "below_786" | None,
        "current_price":   latest price (or None),
        "metrics":         {"sell_vol_change_pct": …,
                             "buy_vol_change_pct": …},
        "last_entry_ts":   timestamp of last fired entry (or None),
      }
    """
    out: Dict[str, Any] = {
        "signal": "none",
        "state": "idle",
        "reason": "Not enough data yet.",
        "swing_low": None,
        "swing_high": None,
        "swing_low_ts": None,
        "swing_high_ts": None,
        "impulse_pct": None,
        "levels": None,
        "current_zone": None,
        "current_price": (samples[-1]["price"] if samples else None),
        "metrics": {"sell_vol_change_pct": None, "buy_vol_change_pct": None},
        "last_entry_ts": (previous_state or {}).get("last_entry_ts"),
        # Only set when signal == "invalidated"; one of
        # "swing_break" | "danger_zone_through" | "failed_swing". None
        # otherwise. Consumed by the alert dispatcher's invalidated body.
        "invalidation_kind": None,
    }

    if len(samples) < 4:
        return out

    window = samples[-lookback:] if lookback else samples
    swing = _find_swing(window)
    if not swing:
        out["reason"] = "No impulse leg detected yet."
        return out
    lo_idx, hi_idx = swing
    impulse_pct = _impulse_pct(window, lo_idx, hi_idx)
    if impulse_pct < MIN_IMPULSE_PCT:
        out["reason"] = (
            f"Impulse too small ({impulse_pct:.1f}%) — need ≥{MIN_IMPULSE_PCT:.0f}%."
        )
        return out

    swing_low = window[lo_idx]
    swing_high = window[hi_idx]
    p_lo = swing_low["price"]
    p_hi = swing_high["price"]
    rng = p_hi - p_lo
    levels = {name: p_hi - rng * ratio for name, ratio in FIB_RATIOS.items()}

    current = samples[-1]["price"]
    out["swing_low"] = p_lo
    out["swing_high"] = p_hi
    out["swing_low_ts"] = swing_low["ts"]
    out["swing_high_ts"] = swing_high["ts"]
    out["impulse_pct"] = round(impulse_pct, 2)
    out["levels"] = {k: round(v, 12) for k, v in levels.items()}

    # Zone classification.
    if current >= levels["fib_382"]:
        zone = "above_382"
    elif current >= levels["fib_500"]:
        zone = "382_500"
    elif current >= levels["fib_618"]:
        zone = "500_618"
    elif current >= levels["fib_786"]:
        zone = "618_786"
    else:
        zone = "below_786"
    out["current_zone"] = zone

    sell_decl, sell_change = _sell_volume_declining(samples)
    buy_inc, buy_change = _buy_volume_increasing(samples)
    out["metrics"]["sell_vol_change_pct"] = round(sell_change, 2)
    out["metrics"]["buy_vol_change_pct"] = round(buy_change, 2)

    # Dedupe: once we've fired an entry for this swing high, suppress
    # further entries until a new higher high forms.
    prev_signal_high = (previous_state or {}).get("entry_swing_high")
    already_fired_this_swing = (
        prev_signal_high is not None and abs(prev_signal_high - p_hi) < 1e-12
    )

    # State machine.
    if zone == "below_786":
        out["state"] = "invalidated"
        out["signal"] = "invalidated"
        # Classify the invalidation so the alert body can tell the user
        # *why* it broke. Priority order matters: swing_break is the most
        # severe (the anchor itself failed); danger_zone_through is the
        # textbook 0.786 slice; failed_swing is the catch-all for setups
        # that shouldn't have been trusted in the first place.
        if current < p_lo:
            out["invalidation_kind"] = "swing_break"
            out["reason"] = (
                f"Price ${current:.6g} closed below the 100% swing-low "
                f"(${p_lo:.6g}) — anchor broken."
            )
        elif impulse_pct < FAILED_SWING_IMPULSE_PCT:
            out["invalidation_kind"] = "failed_swing"
            out["reason"] = (
                f"Fib drawn on a small {impulse_pct:.1f}% impulse leg — "
                f"likely a failed swing or ranging market."
            )
        else:
            out["invalidation_kind"] = "danger_zone_through"
            out["reason"] = (
                f"Price ${current:.6g} sliced through 0.786 "
                f"(${levels['fib_786']:.6g}) without reacting — trend "
                f"likely reversing."
            )
        return out

    # Price is in or past the watch zone (500 or 618 band).
    if zone in ("500_618", "618_786"):
        if already_fired_this_swing:
            out["state"] = "entry_fired"
            out["signal"] = "none"
            out["reason"] = (
                "Already fired entry for this swing high. Waiting for a new "
                "higher high."
            )
            return out

        # Strict-mode entry confirmation.
        latest = samples[-1]
        prev = samples[-2] if len(samples) >= 2 else None
        green_tick = bool(prev and latest["price"] > prev["price"])
        if sell_decl and buy_inc and green_tick:
            out["state"] = "entry_fired"
            out["signal"] = "entry"
            out["reason"] = (
                f"Strict entry: in {('61.8%' if zone == '500_618' else '78.6%')} "
                f"zone, sell volume {sell_change:+.0f}% across pullback, "
                f"buy volume {buy_change:+.0f}% on latest tick."
            )
            out["last_entry_ts"] = latest["ts"]
            return out

        out["state"] = "in_zone"
        out["signal"] = "watching_zone"
        missing: List[str] = []
        if not sell_decl:
            missing.append(f"sell vol {sell_change:+.0f}% (need ≤-{MIN_SELL_VOLUME_DECLINE_PCT:.0f}%)")
        if not buy_inc:
            missing.append(f"buy vol {buy_change:+.0f}% (need ≥+{MIN_BUY_VOLUME_INCREASE_PCT:.0f}%)")
        if not green_tick:
            missing.append("no green tick yet")
        out["reason"] = (
            "In golden-ratio zone "
            f"({'50–61.8%' if zone == '500_618' else '61.8–78.6%'}) — "
            "awaiting confirmation: " + "; ".join(missing) if missing else
            "In golden-ratio zone — awaiting bounce."
        )
        return out

    # Above the zone — either still in pullback or freshly bounced.
    if zone == "382_500":
        out["state"] = "pullback"
        out["signal"] = "none"
        out["reason"] = (
            f"Pullback in progress (38.2–50% retrace). Watching for "
            "deeper retrace into the 50–61.8% zone."
        )
        return out

    # Above 38.2%: still in/near the impulse zone, no pullback to act on.
    out["state"] = "impulse_up"
    out["signal"] = "none"
    out["reason"] = "Impulse leg established. Awaiting pullback."
    return out


def carry_forward(
    new_result: Dict[str, Any],
    previous_state: Optional[Dict[str, Any]],
) -> Dict[str, Any]:
    """Merge `new_result` with carry-over fields from `previous_state` so
    the caller only has to persist a single dict per token.

    Specifically tracks `entry_swing_high` — the swing high at which we
    most recently fired an entry signal, used by `analyze()` to dedupe.
    """
    merged = dict(new_result)
    prev = previous_state or {}
    if new_result.get("signal") == "entry":
        merged["entry_swing_high"] = new_result.get("swing_high")
    else:
        # Keep the prior anchor unless a new higher high invalidates it.
        prev_anchor = prev.get("entry_swing_high")
        new_high = new_result.get("swing_high")
        if (
            prev_anchor is not None
            and new_high is not None
            and new_high > prev_anchor * 1.0000001
        ):
            # New, higher swing high — drop the anchor so the next dip
            # into the zone can fire fresh.
            merged["entry_swing_high"] = None
        else:
            merged["entry_swing_high"] = prev_anchor
    return merged
