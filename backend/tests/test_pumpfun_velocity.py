"""Unit tests for services.pumpfun_velocity (BCVS / F1).

Covers the pure-function surface:
  * _classify thresholds
  * _is_curve_complete byte parsing
  * cache TTL + invalidation
  * analyze() with BCVS_ENABLED=false short-circuits
  * analyze() failure modes return penalty=0

PDA derivation and RPC paths are NOT exercised here \u2014 they need solders +
live Helius and live on a separate smoke test on the VM.

Run with:
    cd backend && python3 -m tests.test_pumpfun_velocity
"""
from __future__ import annotations

import base64
import os
import sys
import time
import traceback

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from services import pumpfun_velocity as pv  # noqa: E402

# ---------------------------------------------------------------------------
# Classification
# ---------------------------------------------------------------------------

def test_classify_fail_fast_and_thin():
    c = pv._classify(time_to_grad=20, steps_to_grad=50)
    assert c["band"] == "fail", c
    assert c["penalty"] == pv.PENALTY_FAIL, c

def test_classify_warn_fast_only():
    c = pv._classify(time_to_grad=20, steps_to_grad=500)
    assert c["band"] == "warn", c
    assert c["penalty"] == pv.PENALTY_WARN, c

def test_classify_warn_thin_only():
    c = pv._classify(time_to_grad=600, steps_to_grad=50)
    assert c["band"] == "warn", c

def test_classify_warn_below_median():
    # 100s and 200 steps \u2014 below the median 4.4min/457 but neither extreme
    c = pv._classify(time_to_grad=100, steps_to_grad=200)
    assert c["band"] == "warn", c

def test_classify_pass_healthy():
    c = pv._classify(time_to_grad=600, steps_to_grad=500)
    assert c["band"] == "pass", c
    assert c["penalty"] == 0, c

# ---------------------------------------------------------------------------
# Curve-complete byte parser
# ---------------------------------------------------------------------------

def _make_curve_account(complete: bool) -> dict:
    """Build a minimal AccountInfo `.value` shape matching what Helius returns
    for a Pump.fun BondingCurve account.

    Layout: 8-byte discriminator + 5*u64 + 1 bool. Byte offset 48 is the bool.
    """
    raw = bytearray(80)
    raw[48] = 1 if complete else 0
    encoded = base64.b64encode(bytes(raw)).decode()
    return {"data": [encoded, "base64"]}

def test_curve_complete_true():
    acct = _make_curve_account(complete=True)
    assert pv._is_curve_complete(acct) is True

def test_curve_complete_false():
    acct = _make_curve_account(complete=False)
    assert pv._is_curve_complete(acct) is False

def test_curve_complete_handles_none():
    assert pv._is_curve_complete(None) is False

def test_curve_complete_handles_truncated_data():
    # Account exists but has less than 49 bytes \u2014 reject.
    truncated = {"data": [base64.b64encode(b"\x00" * 20).decode(), "base64"]}
    assert pv._is_curve_complete(truncated) is False

def test_curve_complete_handles_bad_b64():
    bad = {"data": ["not valid base64 !!!", "base64"]}
    assert pv._is_curve_complete(bad) is False

# ---------------------------------------------------------------------------
# Cache TTL
# ---------------------------------------------------------------------------

def test_cache_round_trip():
    pv._cache.clear()
    payload = {"ok": True, "band": "pass", "penalty": 0}
    pv._cache_put("MINT_A", payload)
    got = pv._cache_get("MINT_A")
    assert got == payload, got

def test_cache_miss_returns_none():
    pv._cache.clear()
    assert pv._cache_get("MISSING") is None

def test_cache_ttl_expires():
    pv._cache.clear()
    payload = {"ok": True}
    pv._cache_put("MINT_B", payload)
    # Force the cached_at into the past by exceeding TTL.
    pv._cache["MINT_B"]["_cached_at"] = time.time() - pv.CACHE_TTL_SECONDS - 10
    assert pv._cache_get("MINT_B") is None
    # And the expired entry is evicted.
    assert "MINT_B" not in pv._cache

# ---------------------------------------------------------------------------
# analyze() short-circuits
# ---------------------------------------------------------------------------

def test_analyze_disabled_returns_zero_penalty():
    saved = pv.ENABLED
    pv.ENABLED = False
    try:
        out = pv.analyze("Es9vMFrzaCERKqq4hxKqQ2tF6Ne9JzVrL9V8XPnK5oTZ")
        assert out["enabled"] is False, out
        assert out["penalty"] == 0, out
        assert out["band"] == "skipped", out
        assert out["skipped_reason"] == "disabled", out
    finally:
        pv.ENABLED = saved

def test_analyze_bad_mint_returns_zero_penalty():
    saved = pv.ENABLED
    pv.ENABLED = True
    pv._cache.clear()
    try:
        out = pv.analyze("not_a_real_pubkey")
        # Either no_pda_lib (no solders) or bad_mint (solders rejects input).
        assert out["penalty"] == 0, out
        assert out["skipped_reason"] in ("no_pda_lib", "bad_mint"), out
        assert out["band"] == "skipped", out
    finally:
        pv.ENABLED = saved

# ---------------------------------------------------------------------------
# Driver
# ---------------------------------------------------------------------------

TESTS = [
    test_classify_fail_fast_and_thin,
    test_classify_warn_fast_only,
    test_classify_warn_thin_only,
    test_classify_warn_below_median,
    test_classify_pass_healthy,
    test_curve_complete_true,
    test_curve_complete_false,
    test_curve_complete_handles_none,
    test_curve_complete_handles_truncated_data,
    test_curve_complete_handles_bad_b64,
    test_cache_round_trip,
    test_cache_miss_returns_none,
    test_cache_ttl_expires,
    test_analyze_disabled_returns_zero_penalty,
    test_analyze_bad_mint_returns_zero_penalty,
]


def main():
    print("Running pumpfun_velocity tests...")
    failed = 0
    for t in TESTS:
        try:
            t()
            print(f"  \u2714 {t.__name__}")
        except Exception:
            failed += 1
            print(f"  \u2718 {t.__name__}")
            traceback.print_exc()
    if failed:
        print(f"\n{failed} test(s) FAILED")
        sys.exit(1)
    print("\nALL TESTS PASSED \u2713")


if __name__ == "__main__":
    main()
