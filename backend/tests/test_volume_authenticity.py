"""Tests for F3 PR-A — Volume Authenticity Score.

Run with:
    cd backend && python3 -m tests.test_volume_authenticity

Convention matches the other test files: plain Python asserts + unittest.mock,
no pytest, no external runners.

Covers:
  1. Each sub-score in isolation — bot-like inputs score high, organic
     inputs score low, sparse inputs return skipped.
  2. WEIGHTS sums to 1.0 exactly.
  3. aggregate() renormalizes when some sub-scores are skipped.
  4. analyze() with <30 swaps marks confidence=low and skips per-swap
     sub-scores, but still runs sub-score 5 on DexScreener data alone.
  5. analyze() with full sample produces a band/emoji and per-swap scores.
  6. analyze() with no Helius + no liquidity returns confidence=unavailable.
  7. fetch_recent_swaps degrades to ("", "helius_not_configured") when no key.
"""
from __future__ import annotations

import os
import sys
import time
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from services import volume_authenticity as va  # noqa: E402
from services.volume_authenticity import Swap   # noqa: E402


# ---------------------------------------------------------------------------
# Fixture builders
# ---------------------------------------------------------------------------


def make_bot_swaps(n: int = 60, sol: float = 0.42, gap: int = 30) -> list:
    """Perfectly alternating buys/sells, identical sizes, identical gaps,
    and traffic concentrated on 3 wallets — classic wash farm shape.
    """
    wallets = ["WashA111111111", "WashB222222222", "WashC333333333"]
    swaps = []
    base = 1_700_000_000
    for i in range(n):
        swaps.append(Swap(
            signature=f"sig_{i}",
            block_time=base + i * gap,
            signer=wallets[i % 3],
            side="buy" if i % 2 == 0 else "sell",
            sol_amount=sol,
        ))
    return swaps


def make_organic_swaps(n: int = 60) -> list:
    """Lopsided buy bias, broad size distribution, many wallets, irregular
    timing — looks like organic momentum.
    """
    import random
    rnd = random.Random(42)
    swaps = []
    base = 1_700_000_000
    t = base
    for i in range(n):
        # Bursty timing: most gaps small, some large.
        gap = rnd.choice([2, 4, 7, 15, 60, 180, 5, 9, 12])
        t += gap
        # 75% buys — lopsided like a real pump.
        side = "buy" if rnd.random() < 0.75 else "sell"
        # Wide SOL distribution from 0.01 to 5.
        sol = rnd.choice([0.01, 0.05, 0.2, 0.4, 1.1, 2.5, 0.08, 0.66, 3.7])
        signer = f"Org{i:04d}{'x' * 30}"  # unique signer per swap
        swaps.append(Swap(
            signature=f"sig_{i}", block_time=t, signer=signer,
            side=side, sol_amount=sol,
        ))
    return swaps


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------


def test_weights_sum_to_one() -> None:
    assert abs(sum(va.WEIGHTS.values()) - 1.0) < 1e-9
    assert set(va.WEIGHTS.keys()) == {
        "buy_sell_symmetry", "tx_size_dispersion",
        "wallet_concentration", "time_clustering", "volume_liquidity_ratio",
    }
    print("  ✔ WEIGHTS sum to 1.0 and cover all 5 sub-scores")


def test_buy_sell_symmetry_extremes() -> None:
    bot = make_bot_swaps(60)
    s_bot = va.score_buy_sell_symmetry(bot)
    assert not s_bot.skipped
    assert s_bot.score >= 90, f"perfect 50/50 should score ~100, got {s_bot.score}"

    organic = make_organic_swaps(60)
    s_org = va.score_buy_sell_symmetry(organic)
    # 75/25 buy bias -> symmetry = 1 - 2*0.25 = 0.5 -> score ~50, allow window.
    assert s_org.score < s_bot.score
    assert s_org.score <= 60, f"lopsided organic should score <60, got {s_org.score}"

    # Sparse → skipped.
    s_sparse = va.score_buy_sell_symmetry(bot[:2])
    assert s_sparse.skipped is True
    print("  ✔ buy_sell_symmetry: bot=100, organic<60, sparse=skipped")


def test_tx_size_dispersion_extremes() -> None:
    bot = make_bot_swaps(60, sol=0.42)
    s_bot = va.score_tx_size_dispersion(bot)
    assert s_bot.score >= 95, f"identical sizes should score ~100, got {s_bot.score}"

    organic = make_organic_swaps(60)
    s_org = va.score_tx_size_dispersion(organic)
    assert s_org.score <= 40, f"wide distribution should score <=40, got {s_org.score}"

    # Single swap → can't compute CV → skipped.
    one = [Swap("s", 1, "w", "buy", 1.0)]
    s_one = va.score_tx_size_dispersion(one)
    assert s_one.skipped is True
    print("  ✔ tx_size_dispersion: identical=~100, varied<=40, single=skipped")


def test_wallet_concentration_extremes() -> None:
    bot = make_bot_swaps(60)         # only 3 wallets
    s_bot = va.score_wallet_concentration(bot)
    assert not s_bot.skipped
    assert s_bot.score >= 95, f"3 wallets / 60 swaps should score ~100, got {s_bot.score}"

    organic = make_organic_swaps(60)  # unique signer each swap
    s_org = va.score_wallet_concentration(organic)
    # top-5 share is at most 5/60 = ~8% → score 0
    assert s_org.score == 0.0

    # <5 swaps → skipped.
    s_sparse = va.score_wallet_concentration(bot[:3])
    assert s_sparse.skipped is True
    print("  ✔ wallet_concentration: 3-wallet=~100, unique=0, sparse=skipped")


def test_time_clustering_extremes() -> None:
    bot = make_bot_swaps(60, gap=30)  # metronome, gap=30s exactly
    s_bot = va.score_time_clustering(bot)
    assert s_bot.score >= 95, f"perfect metronome should score ~100, got {s_bot.score}"

    organic = make_organic_swaps(60)  # bursty gaps
    s_org = va.score_time_clustering(organic)
    assert s_org.score <= 50, f"bursty timing should score <=50, got {s_org.score}"
    print("  ✔ time_clustering: metronome=~100, bursty<=50")


def test_volume_liquidity_ratio_curve() -> None:
    # ratio=2x at the floor → 0
    s0 = va.score_volume_liquidity_ratio(20_000, 10_000)
    assert s0.score == 0.0
    # ratio=5x → 50
    s5 = va.score_volume_liquidity_ratio(50_000, 10_000)
    assert abs(s5.score - 50.0) < 0.01
    # ratio=10x → 100
    s10 = va.score_volume_liquidity_ratio(100_000, 10_000)
    assert s10.score == 100.0
    # ratio=20x → still 100 (clamped)
    s20 = va.score_volume_liquidity_ratio(200_000, 10_000)
    assert s20.score == 100.0
    # Missing liquidity → skipped, not crash.
    s_no = va.score_volume_liquidity_ratio(50_000, 0)
    assert s_no.skipped is True
    print("  ✔ volume_liquidity_ratio: 2x=0, 5x=50, 10x=100, no-liq=skipped")


def test_aggregate_renormalizes_when_skipped() -> None:
    # One active 50-pointer with weight 0.25; two skipped. Final should be 50.
    subs = [
        va.SubScore("tx_size_dispersion", 50.0, 0.25, "...", skipped=False),
        va.SubScore("buy_sell_symmetry", 0.0, 0.20, "...", skipped=True),
        va.SubScore("wallet_concentration", 0.0, 0.25, "...", skipped=True),
    ]
    score, meta = va.aggregate(subs)
    assert abs(score - 50.0) < 1e-6, f"expected renormalized 50, got {score}"
    assert meta["band"] in ("organic", "suspicious", "likely_wash", "unknown")
    # All skipped → unknown band.
    score, meta = va.aggregate([
        va.SubScore("x", 0.0, 0.5, "...", skipped=True),
    ])
    assert meta["band"] == "unknown"
    print("  ✔ aggregate renormalizes weights over active sub-scores")


def test_analyze_low_confidence_when_few_swaps() -> None:
    # Provide fewer than MIN_INSPECTED_FOR_PER_SWAP swaps.
    sparse = make_bot_swaps(10)
    dex = {"total_volume_24h": 50_000, "total_liquidity_usd": 10_000}
    result = va.analyze(
        mint="MintAA1111111111111111111111111111111111111",
        dexscreener_block=dex,
        pair_address="PAIR_AA",
        swaps=sparse,
    )
    assert result["ok"] is True
    assert result["confidence"] == "low"
    # The volume/liquidity score (5x → 50) should still run.
    sub_map = {s["name"]: s for s in result["sub_scores"]}
    assert sub_map["volume_liquidity_ratio"]["skipped"] is False
    assert sub_map["buy_sell_symmetry"]["skipped"] is True
    # Headline score should equal the vol/liq score since it's the only active one.
    assert abs(result["score"] - 50.0) < 0.1
    print("  ✔ analyze with <30 swaps: confidence=low, only vol/liq active")


def test_analyze_full_sample_high_confidence_bot() -> None:
    swaps = make_bot_swaps(80)
    dex = {"total_volume_24h": 150_000, "total_liquidity_usd": 10_000}  # 15x
    result = va.analyze(
        mint="MintBB1111111111111111111111111111111111111",
        dexscreener_block=dex,
        pair_address="PAIR_BB",
        swaps=swaps,
    )
    assert result["ok"] is True
    assert result["confidence"] == "high"
    assert result["score"] >= 85, f"bot sample should score very high; got {result['score']}"
    assert result["band"] == "likely_wash"
    assert result["emoji"] == "🤖"
    assert result["sample"]["swaps_inspected"] == 80
    # All 5 sub-scores should be active (none skipped).
    sub_map = {s["name"]: s for s in result["sub_scores"]}
    assert all(not sub_map[k]["skipped"] for k in va.WEIGHTS.keys())
    print(f"  ✔ analyze full bot sample → score={result['score']} band=likely_wash")


def test_analyze_full_sample_organic_low_score() -> None:
    swaps = make_organic_swaps(80)
    dex = {"total_volume_24h": 12_000, "total_liquidity_usd": 10_000}  # 1.2x
    result = va.analyze(
        mint="MintCC1111111111111111111111111111111111111",
        dexscreener_block=dex,
        pair_address="PAIR_CC",
        swaps=swaps,
    )
    assert result["ok"] is True
    assert result["confidence"] == "high"
    assert result["score"] <= 30, f"organic sample should be organic-band, got {result['score']}"
    assert result["band"] == "organic"
    print(f"  ✔ analyze full organic sample → score={result['score']} band=organic")


def test_analyze_unavailable_when_no_data() -> None:
    # No swaps AND no liquidity reported.
    result = va.analyze(
        mint="MintDD1111111111111111111111111111111111111",
        dexscreener_block={"total_volume_24h": 0, "total_liquidity_usd": 0},
        pair_address="",
        swaps=[],
    )
    assert result["ok"] is False
    assert result["confidence"] == "unavailable"
    assert result["score"] is None
    assert result["band"] == "unknown"
    print("  ✔ analyze with no data → unavailable / score=None")


def test_fetch_recent_swaps_skips_when_no_helius_key() -> None:
    # Force the constant off for the duration of this call.
    with patch.object(va, "HELIUS_RPC_URL", ""):
        swaps, reason = va.fetch_recent_swaps("PAIR_X", "MINT_X")
    assert swaps == []
    assert reason == "helius_not_configured"

    # And when key is present but no pool_address.
    with patch.object(va, "HELIUS_RPC_URL", "https://example.com/?api-key=fake"):
        swaps, reason = va.fetch_recent_swaps("", "MINT_X")
    assert swaps == []
    assert reason == "no_pool_address"
    print("  ✔ fetch_recent_swaps degrades cleanly without key or pool")


# ---------------------------------------------------------------------------
# Runner
# ---------------------------------------------------------------------------


def run_all() -> None:
    print("Running volume_authenticity tests...")
    test_weights_sum_to_one()
    test_buy_sell_symmetry_extremes()
    test_tx_size_dispersion_extremes()
    test_wallet_concentration_extremes()
    test_time_clustering_extremes()
    test_volume_liquidity_ratio_curve()
    test_aggregate_renormalizes_when_skipped()
    test_analyze_low_confidence_when_few_swaps()
    test_analyze_full_sample_high_confidence_bot()
    test_analyze_full_sample_organic_low_score()
    test_analyze_unavailable_when_no_data()
    test_fetch_recent_swaps_skips_when_no_helius_key()
    print("\nALL TESTS PASSED ✓")


if __name__ == "__main__":
    run_all()
