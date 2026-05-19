"""Tests for the Helius on-chain sells-evidence path in services.honeypot.

Run manually with:
    cd backend && python3 -m tests.test_honeypot

Covers:
    1. When Jupiter has no route but Helius shows successful recent sells,
       verdict becomes 'safe' with strategy='helius-evidence'.
    2. When Jupiter has no route AND Helius sampled txs but saw no sells,
       verdict stays 'unverified_but_tradeable' with an explanatory reason.
    3. When HELIUS_API_KEY is unset, behavior matches the legacy code path
       (unverified_but_tradeable, no Helius lookup attempted).
    4. _looks_like_sell correctly classifies a sell, ignores buys, and
       ignores failed transactions.
    5. honeypot_check_payload renders the Helius-evidence pass row.

No pytest required. Plain asserts + unittest.mock.
"""
from __future__ import annotations

import os
import sys
import time
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from services import honeypot  # noqa: E402

MINT = "MintAAA111111111111111111111111111111111111"
POOL = "PoolBBB222222222222222222222222222222222222"
USER = "UserCCC333333333333333333333333333333333333"
WSOL = honeypot.WSOL_MINT


# ---------------------------------------------------------------------------
# Fixture builders
# ---------------------------------------------------------------------------
def _report_with_pair(pair_address: str = POOL,
                     liq_usd: float = 5_000.0,
                     vol_usd: float = 5_000.0) -> dict:
    """Minimal report matching what scanner.py builds for honeypot input."""
    return {
        "mint": MINT,
        "mint_info": {"freeze_authority": None, "supply": 1_000_000_000},
        "holders": [],
        "dexscreener": {
            "total_liquidity_usd": liq_usd,
            "total_volume_24h": vol_usd,
            "pairs": [
                {
                    "pairAddress": pair_address,
                    "dexId": "raydium",
                    "liquidity": {"usd": liq_usd},
                },
            ],
        },
    }


def _sell_tx(now: int, age_sec: int = 60) -> dict:
    """A parsed Solana tx where the user sells MINT to POOL for WSOL out."""
    return {
        "blockTime": now - age_sec,
        "transaction": {
            "message": {
                "accountKeys": [
                    {"pubkey": USER}, {"pubkey": POOL},
                ],
            },
        },
        "meta": {
            "err": None,
            "preTokenBalances": [
                {"owner": USER, "mint": MINT,
                 "uiTokenAmount": {"uiAmount": 1000.0, "amount": "1000", "decimals": 0}},
                {"owner": POOL, "mint": MINT,
                 "uiTokenAmount": {"uiAmount": 5000.0, "amount": "5000", "decimals": 0}},
                {"owner": POOL, "mint": WSOL,
                 "uiTokenAmount": {"uiAmount": 10.0, "amount": "10000000000", "decimals": 9}},
            ],
            "postTokenBalances": [
                # User sold all 1000 tokens.
                {"owner": USER, "mint": MINT,
                 "uiTokenAmount": {"uiAmount": 0.0, "amount": "0", "decimals": 0}},
                # Pool gained 1000 tokens.
                {"owner": POOL, "mint": MINT,
                 "uiTokenAmount": {"uiAmount": 6000.0, "amount": "6000", "decimals": 0}},
                # Pool gave away 1 WSOL.
                {"owner": POOL, "mint": WSOL,
                 "uiTokenAmount": {"uiAmount": 9.0, "amount": "9000000000", "decimals": 9}},
            ],
            "preBalances": [10_000_000_000, 5_000_000_000],
            "postBalances": [10_999_995_000, 4_000_005_000],
        },
    }


def _buy_tx(now: int, age_sec: int = 60) -> dict:
    """Inverse of _sell_tx: user buys MINT (pool gives mint, receives WSOL).
    Should NOT count as a sell."""
    return {
        "blockTime": now - age_sec,
        "transaction": {"message": {"accountKeys": [{"pubkey": USER}, {"pubkey": POOL}]}},
        "meta": {
            "err": None,
            "preTokenBalances": [
                {"owner": POOL, "mint": MINT,
                 "uiTokenAmount": {"uiAmount": 5000.0, "amount": "5000", "decimals": 0}},
                {"owner": POOL, "mint": WSOL,
                 "uiTokenAmount": {"uiAmount": 10.0, "amount": "10000000000", "decimals": 9}},
            ],
            "postTokenBalances": [
                # Pool LOST mint (gave to user) -> negative pool_mint_delta.
                {"owner": POOL, "mint": MINT,
                 "uiTokenAmount": {"uiAmount": 4000.0, "amount": "4000", "decimals": 0}},
                {"owner": POOL, "mint": WSOL,
                 "uiTokenAmount": {"uiAmount": 11.0, "amount": "11000000000", "decimals": 9}},
            ],
            "preBalances": [10_000_000_000, 5_000_000_000],
            "postBalances": [9_000_005_000, 5_999_995_000],
        },
    }


def _failed_sell_tx(now: int, age_sec: int = 60) -> dict:
    tx = _sell_tx(now, age_sec)
    tx["meta"]["err"] = {"InstructionError": [0, "Custom"]}
    return tx


# ---------------------------------------------------------------------------
# _looks_like_sell unit tests
# ---------------------------------------------------------------------------
def test_looks_like_sell_classifies_sell():
    now = int(time.time())
    assert honeypot._looks_like_sell(_sell_tx(now), POOL, MINT) is True
    print("  ✓ _looks_like_sell true on a sell")


def test_looks_like_sell_rejects_buy():
    now = int(time.time())
    assert honeypot._looks_like_sell(_buy_tx(now), POOL, MINT) is False
    print("  ✓ _looks_like_sell false on a buy")


def test_looks_like_sell_rejects_failed_tx():
    now = int(time.time())
    assert honeypot._looks_like_sell(_failed_sell_tx(now), POOL, MINT) is False
    print("  ✓ _looks_like_sell false on failed tx")


# ---------------------------------------------------------------------------
# helius_sells_evidence integration test (via mocked _post_helius)
# ---------------------------------------------------------------------------
def _make_helius_mock(sigs: list, txs_by_sig: dict):
    """Return a side_effect callable that mimics _post_helius for the two
    methods we use."""
    def _side_effect(method, params):
        if method == "getSignaturesForAddress":
            return {"result": sigs}
        if method == "getTransaction":
            sig = params[0]
            return {"result": txs_by_sig.get(sig)}
        return None
    return _side_effect


def test_helius_evidence_counts_recent_sells():
    now = int(time.time())
    sigs = [
        {"signature": "sigA", "blockTime": now - 30, "err": None},
        {"signature": "sigB", "blockTime": now - 120, "err": None},
        {"signature": "sigC", "blockTime": now - 9_999, "err": None},  # outside window
        {"signature": "sigD", "blockTime": now - 60, "err": {"X": 1}},  # failed sig
    ]
    txs = {
        "sigA": _sell_tx(now, age_sec=30),
        "sigB": _buy_tx(now, age_sec=120),  # should NOT count as sell
    }
    with patch.object(honeypot, "HELIUS_RPC_URL", "https://fake-helius/"), \
         patch.object(honeypot, "_post_helius", side_effect=_make_helius_mock(sigs, txs)):
        ev = honeypot.helius_sells_evidence(MINT, POOL, lookback_seconds=15 * 60)
    assert ev["ok"] is True, ev
    assert ev["recent_sells"] == 1, ev
    assert ev["sampled"] == 2, ev
    assert ev["newest_sell_age_seconds"] is not None
    print("  ✓ helius_sells_evidence counts only successful recent sells")


def test_helius_evidence_skipped_when_no_key():
    with patch.object(honeypot, "HELIUS_RPC_URL", ""):
        ev = honeypot.helius_sells_evidence(MINT, POOL)
    assert ev["ok"] is False
    assert ev["skipped_reason"] == "helius_not_configured"
    print("  ✓ helius_sells_evidence skipped cleanly when HELIUS_API_KEY missing")


# ---------------------------------------------------------------------------
# analyze_honeypot integration test
# ---------------------------------------------------------------------------
def _force_no_jupiter_route(monkeypatch_target=honeypot):
    """Patch the buy ladder so analyze_honeypot enters the no-route branch."""
    return patch.object(
        monkeypatch_target,
        "_try_buy_with_fallbacks",
        return_value={"buy": None, "attempts": [], "dex_labels_tried": []},
    )


def test_analyze_promotes_to_safe_when_helius_shows_recent_sells():
    now = int(time.time())
    sigs = [{"signature": "sigA", "blockTime": now - 45, "err": None}]
    txs = {"sigA": _sell_tx(now, age_sec=45)}
    with _force_no_jupiter_route(), \
         patch.object(honeypot, "HELIUS_RPC_URL", "https://fake-helius/"), \
         patch.object(honeypot, "_post_helius", side_effect=_make_helius_mock(sigs, txs)):
        out = honeypot.analyze_honeypot(MINT, _report_with_pair())
    assert out["verdict"] == "safe", out
    assert out["strategy"] == "helius-evidence", out
    assert out["can_sell"] is True
    assert out["helius_evidence"]["recent_sells"] == 1
    payload = honeypot.honeypot_check_payload(out)
    assert payload["status"] == "pass"
    assert "Helius" in payload["detail"]
    print("  ✓ analyze_honeypot promotes to safe when Helius shows recent sells")


def test_analyze_stays_unverified_when_helius_sees_no_sells():
    now = int(time.time())
    # Pool has activity but it's all buys (no successful sells).
    sigs = [
        {"signature": "sigA", "blockTime": now - 30, "err": None},
        {"signature": "sigB", "blockTime": now - 60, "err": None},
    ]
    txs = {
        "sigA": _buy_tx(now, age_sec=30),
        "sigB": _buy_tx(now, age_sec=60),
    }
    with _force_no_jupiter_route(), \
         patch.object(honeypot, "HELIUS_RPC_URL", "https://fake-helius/"), \
         patch.object(honeypot, "_post_helius", side_effect=_make_helius_mock(sigs, txs)):
        out = honeypot.analyze_honeypot(MINT, _report_with_pair())
    assert out["verdict"] == "unverified_but_tradeable", out
    assert out["strategy"] == "helius-evidence", out
    assert out["helius_evidence"]["recent_sells"] == 0
    assert out["helius_evidence"]["sampled"] == 2
    payload = honeypot.honeypot_check_payload(out)
    assert payload["status"] == "warn"
    assert "no successful sells" in payload["detail"]
    print("  ✓ analyze_honeypot stays unverified when Helius sees no sells")


def test_analyze_when_helius_not_configured_falls_back_to_legacy_message():
    with _force_no_jupiter_route(), \
         patch.object(honeypot, "HELIUS_RPC_URL", ""):
        out = honeypot.analyze_honeypot(MINT, _report_with_pair())
    assert out["verdict"] == "unverified_but_tradeable", out
    assert out["helius_evidence"]["skipped_reason"] == "helius_not_configured"
    # Reason mentions Helius not configured for transparency.
    joined = " ".join(out["reasons"])
    assert "Helius is not configured" in joined, joined
    payload = honeypot.honeypot_check_payload(out)
    assert payload["status"] == "warn"
    print("  ✓ analyze_honeypot falls back cleanly when HELIUS_API_KEY missing")


# ---------------------------------------------------------------------------
# Runner
# ---------------------------------------------------------------------------
def run_all():
    print("Running honeypot Helius-evidence tests...")
    test_looks_like_sell_classifies_sell()
    test_looks_like_sell_rejects_buy()
    test_looks_like_sell_rejects_failed_tx()
    test_helius_evidence_counts_recent_sells()
    test_helius_evidence_skipped_when_no_key()
    test_analyze_promotes_to_safe_when_helius_shows_recent_sells()
    test_analyze_stays_unverified_when_helius_sees_no_sells()
    test_analyze_when_helius_not_configured_falls_back_to_legacy_message()
    print("\nALL HONEYPOT TESTS PASSED ✓")


if __name__ == "__main__":
    run_all()
