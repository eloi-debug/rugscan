"""Regression tests for the fib_analyzer threshold inversion (B10 / F7).

The bug: MIN_IMPULSE_PCT (entry gate) was 5.0 while FAILED_SWING_IMPULSE_PCT
(invalidation label) was 8.0. An impulse in the 5–8% band could pass the entry
gate, fire an `entry`, then on invalidation be retroactively labelled a
`failed_swing` — a self-contradictory pair. The fix pins MIN_IMPULSE_PCT to
FAILED_SWING_IMPULSE_PCT so any leg long enough to act on is long enough to
trust.

These tests are pure (no I/O).

Run with:
    cd backend && python3 -m tests.test_fib_threshold
"""
from __future__ import annotations

import os
import sys
import traceback

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from services import fib_analyzer as fib  # noqa: E402


def _mk(price, ts, buy=0.0, sell=0.0):
    return {"ts": float(ts), "price": float(price),
            "buy_vol_usd": float(buy), "sell_vol_usd": float(sell)}


def test_entry_gate_is_at_least_failed_swing_threshold():
    """The core invariant that prevents the contradiction."""
    assert fib.MIN_IMPULSE_PCT >= fib.FAILED_SWING_IMPULSE_PCT, (
        fib.MIN_IMPULSE_PCT, fib.FAILED_SWING_IMPULSE_PCT)


def test_small_impulse_below_gate_never_enters():
    """A 6% impulse (between the old 5.0 gate and 8.0 failed-swing line) must
    be rejected before any entry — no swing acted on at all."""
    samples = [_mk(100, 0), _mk(101, 1), _mk(103, 2), _mk(106, 3), _mk(104, 4)]
    out = fib.analyze(samples)
    assert out["signal"] in ("none",), out
    assert out["state"] in ("idle",), out
    assert "too small" in out["reason"].lower(), out


def test_invalidation_of_entered_swing_is_never_failed_swing():
    """Any swing that could have entered (impulse >= gate >= failed-swing
    threshold) must, when it breaks down through 0.786, be classified as
    danger_zone_through or swing_break — never failed_swing."""
    # Build a clean ~20% impulse up, then crash the price below the 0.786 level
    # but NOT below the swing low (so it's danger_zone_through, not swing_break).
    samples = [
        _mk(100, 0), _mk(105, 1), _mk(112, 2), _mk(120, 3),  # impulse to 120
        _mk(103, 4),  # crash: 120 -> 103. range=20, 0.786 level = 120-15.72=104.28
    ]
    out = fib.analyze(samples)
    assert out["signal"] == "invalidated", out
    assert out["invalidation_kind"] in ("danger_zone_through", "swing_break"), out
    assert out["invalidation_kind"] != "failed_swing", out


def test_in_zone_entry_does_not_emit_failed_swing():
    """A healthy 20% impulse that pulls back INTO the 50–61.8% golden zone must
    surface as watching_zone/entry, never as a failed_swing invalidation."""
    # Impulse 100 -> 120 (20%). range=20. 0.5 level=110, 0.618 level=107.64.
    # Close at 108 sits in the 500_618 band.
    samples = [
        _mk(100, 0), _mk(106, 1), _mk(113, 2), _mk(120, 3),  # impulse to 120
        _mk(108, 4),                                          # pullback into zone
    ]
    out = fib.analyze(samples)
    assert out["signal"] in ("watching_zone", "entry"), out
    assert out["invalidation_kind"] is None, out
    assert out["current_zone"] in ("500_618", "618_786"), out


TESTS = [
    test_entry_gate_is_at_least_failed_swing_threshold,
    test_small_impulse_below_gate_never_enters,
    test_invalidation_of_entered_swing_is_never_failed_swing,
    test_in_zone_entry_does_not_emit_failed_swing,
]


def main():
    print("Running fib_analyzer threshold regression tests...")
    failed = 0
    for t in TESTS:
        try:
            t()
            print(f"  ✔ {t.__name__}")
        except Exception:
            failed += 1
            print(f"  ✘ {t.__name__}")
            traceback.print_exc()
    if failed:
        print(f"\n{failed} test(s) FAILED")
        sys.exit(1)
    print("\nALL TESTS PASSED ✓")


if __name__ == "__main__":
    main()
