"""Volume authenticity / wash-trade detection (F3 PR-A).

Given a scanned token (with its DexScreener primary pair) we score how
likely the reported trading activity is organic vs bot/wash. We surface a
single 0-100 "wash score" plus five interpretable sub-scores:

    1. buy/sell symmetry         (weight 20%)
       Wash bots round-trip — buy then sell the same size in quick
       succession. Over a meaningful sample the buy/sell tx count split
       collapses to ~50/50. Genuine momentum is lopsided.

    2. tx-size dispersion         (weight 25%)
       Wash farms reuse identical or near-identical SOL amounts on every
       swap. Real traders use a continuum of sizes. Measured by the
       coefficient of variation (CV = stdev/mean) of swap amounts.

    3. wallet concentration       (weight 25%)
       Most volume coming from a tiny set of signers is the strongest
       single wash signal we can pull from RPC.

    4. time clustering            (weight 10%)
       Bots fire on a metronome — inter-arrival times collapse to a
       narrow band. Coefficient of variation again, but on tx gaps.

    5. volume / liquidity ratio   (weight 20%)
       Pure DexScreener heuristic: real $20k-liquidity tokens cannot
       sustain 10x+ daily turnover. Above ~5x on a small-cap pool it is
       almost always wash. Does not require Helius.

Higher score = more wash-like. Bands:
    0-30  organic    🧑
   31-69  suspicious ⚠️
  70-100  likely wash 🤖

Design rules (locked):
  - Sample 200 swap signatures from Helius per scan (configurable).
  - If we end up with fewer than 30 inspected swaps for the per-swap
    sub-scores (1-4), we DO NOT publish those scores — instead the
    output's `confidence` is "low" and the per-swap sub-scores are
    omitted. The volume/liquidity sub-score (5) still runs on
    DexScreener data alone.
  - All Helius failures degrade gracefully. The scanner must never crash
    because of wash detection.

This module is read-only. It does not write to any database and is never
called from the watchlist tick — it runs as part of full /api/scan only.
"""

from __future__ import annotations

import logging
import math
import os
import time
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple

import httpx

log = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Config (env-overridable)
# ---------------------------------------------------------------------------

_HELIUS_API_KEY = os.environ.get("HELIUS_API_KEY", "")
HELIUS_RPC_URL = (
    f"https://mainnet.helius-rpc.com/?api-key={_HELIUS_API_KEY}"
    if _HELIUS_API_KEY
    else ""
)

# Inline sample size. Dropped 200 -> 75: the CV/symmetry/concentration
# signals saturate well before 200 samples, and 200 serial getTransaction
# calls on every full scan was a dominant latency term (F4). MIN_INSPECTED
# (30) still gates the per-swap sub-scores, so confidence is unchanged for
# pools with fewer than 75 swaps. Override with VOLAUTH_SAMPLE_LIMIT for an
# opt-in deep mode.
SAMPLE_LIMIT = int(os.environ.get("VOLAUTH_SAMPLE_LIMIT", "75"))
MIN_INSPECTED_FOR_PER_SWAP = int(os.environ.get("VOLAUTH_MIN_INSPECTED", "30"))
RPC_TIMEOUT_SEC = float(os.environ.get("VOLAUTH_RPC_TIMEOUT", "12"))

# Cap how many parsed-tx fetches we issue per scan (each one is a Helius
# call). 200 is the sweet spot the user picked; we'll trim to this from the
# signature list which may be slightly larger.
MAX_TX_FETCHES = SAMPLE_LIMIT

# Weights MUST sum to 1.0. Keep them as a single dict so the test file can
# import + verify.
WEIGHTS = {
    "buy_sell_symmetry": 0.20,
    "tx_size_dispersion": 0.25,
    "wallet_concentration": 0.25,
    "time_clustering": 0.10,
    "volume_liquidity_ratio": 0.20,
}
assert abs(sum(WEIGHTS.values()) - 1.0) < 1e-9, "WEIGHTS must sum to 1.0"

# Bands
BAND_ORGANIC_MAX = 30
BAND_SUSPICIOUS_MAX = 69

WSOL_MINT = "So11111111111111111111111111111111111111112"


# ---------------------------------------------------------------------------
# Types
# ---------------------------------------------------------------------------


@dataclass
class Swap:
    """Normalized swap record extracted from a Helius parsed transaction."""
    signature: str
    block_time: int                # unix seconds
    signer: str                    # first writable signer of the tx
    side: str                      # "buy" | "sell" | "unknown"
    sol_amount: float              # absolute SOL legged in/out of the pool

    def as_dict(self) -> Dict[str, Any]:
        return {
            "signature": self.signature,
            "block_time": self.block_time,
            "signer": self.signer,
            "side": self.side,
            "sol_amount": self.sol_amount,
        }


@dataclass
class SubScore:
    name: str
    score: float                   # 0..100, higher = more wash-like
    weight: float
    finding: str                   # plain-English one-liner for the UI
    metric: Optional[float] = None # raw numeric metric for inspection
    skipped: bool = False

    def as_dict(self) -> Dict[str, Any]:
        return {
            "name": self.name,
            "score": round(self.score, 1) if not self.skipped else None,
            "weight": self.weight,
            "finding": self.finding,
            "metric": (round(self.metric, 4) if isinstance(self.metric, (int, float)) else None),
            "skipped": self.skipped,
        }


# ---------------------------------------------------------------------------
# Helius helpers (mirrors honeypot._post_helius but isolated so wash
# detection can be tested without dragging the honeypot module in).
# ---------------------------------------------------------------------------


def _post_helius(method: str, params: list) -> Optional[Dict[str, Any]]:
    if not HELIUS_RPC_URL:
        return None
    body = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params}
    try:
        with httpx.Client(timeout=RPC_TIMEOUT_SEC) as c:
            r = c.post(
                HELIUS_RPC_URL,
                json=body,
                headers={"Content-Type": "application/json"},
            )
        if r.status_code >= 400:
            log.warning("volauth helius %s http %s", method, r.status_code)
            return None
        return r.json()
    except Exception as e:
        log.warning("volauth helius %s error: %s", method, e)
        return None


# ---------------------------------------------------------------------------
# Swap extraction
# ---------------------------------------------------------------------------


def _row_amount(row: Dict[str, Any]) -> float:
    ta = row.get("uiTokenAmount") or {}
    v = ta.get("uiAmount")
    if isinstance(v, (int, float)):
        return float(v)
    try:
        amt = int(ta.get("amount") or 0)
        dec = int(ta.get("decimals") or 0)
        return amt / (10 ** dec) if dec >= 0 else float(amt)
    except Exception:
        return 0.0


def _parse_swap(
    tx: Dict[str, Any],
    pool_address: str,
    mint: str,
) -> Optional[Swap]:
    """Convert a Helius parsed tx into a Swap record. Returns None for txs
    that don't look like a swap on this pool.

    "side" is inferred from the pool's token-balance delta on `mint`:
      - mint flowed INTO pool  -> user sold (side = "sell")
      - mint flowed OUT of pool -> user bought (side = "buy")
    "sol_amount" is the absolute change in the pool's WSOL leg (preferred)
    or the pool's native SOL pre/post-balance delta (fallback).
    """
    meta = (tx or {}).get("meta") or {}
    if meta.get("err") is not None:
        return None

    pre = meta.get("preTokenBalances") or []
    post = meta.get("postTokenBalances") or []

    def to_map(rows: List[Dict[str, Any]]) -> Dict[Tuple[str, str], float]:
        m: Dict[Tuple[str, str], float] = {}
        for r in rows:
            owner = r.get("owner") or ""
            row_mint = r.get("mint") or ""
            if not owner or not row_mint:
                continue
            m[(owner, row_mint)] = _row_amount(r)
        return m

    pre_map = to_map(pre)
    post_map = to_map(post)

    pool_mint_delta = post_map.get((pool_address, mint), 0.0) - pre_map.get((pool_address, mint), 0.0)
    if pool_mint_delta == 0:
        return None

    side = "sell" if pool_mint_delta > 0 else "buy"

    # SOL leg: WSOL token-balance delta on the pool first.
    pool_wsol_pre = pre_map.get((pool_address, WSOL_MINT), 0.0)
    pool_wsol_post = post_map.get((pool_address, WSOL_MINT), 0.0)
    sol_amount = abs(pool_wsol_post - pool_wsol_pre)

    if sol_amount == 0:
        # Fall back to native SOL balance delta on the pool account.
        keys_list = (tx.get("transaction") or {}).get("message", {}).get("accountKeys") or []
        norm_keys = [
            (k.get("pubkey") if isinstance(k, dict) else k) for k in keys_list
        ]
        if pool_address in norm_keys:
            idx = norm_keys.index(pool_address)
            try:
                pre_b = (meta.get("preBalances") or [])[idx]
                post_b = (meta.get("postBalances") or [])[idx]
                sol_amount = abs(post_b - pre_b) / 1e9
            except Exception:
                sol_amount = 0.0

    # Best-effort signer: first writable signer in the message.
    signer = ""
    try:
        keys_list = (tx.get("transaction") or {}).get("message", {}).get("accountKeys") or []
        for k in keys_list:
            if isinstance(k, dict):
                if k.get("signer"):
                    signer = k.get("pubkey") or ""
                    break
            else:
                # legacy encoding — first key is fee payer / signer.
                signer = k
                break
    except Exception:
        signer = ""

    block_time = tx.get("blockTime")
    if not isinstance(block_time, int):
        return None

    return Swap(
        signature=(tx.get("transaction") or {}).get("signatures", [""])[0] or "",
        block_time=block_time,
        signer=signer,
        side=side,
        sol_amount=float(sol_amount),
    )


def fetch_recent_swaps(
    pool_address: str,
    mint: str,
    limit: int = SAMPLE_LIMIT,
    rpc: Optional[Any] = None,
) -> Tuple[List[Swap], Optional[str]]:
    """Pull up to `limit` swaps from the pool. Returns (swaps, error_reason).
    On any failure swaps is [] and error_reason is set.

    When `rpc` (the scanner's SharedRpc) is supplied, all RPC goes through its
    failover client + per-scan cache; otherwise we use the single-endpoint
    Helius client, which requires HELIUS_API_KEY.
    """
    if rpc is None and not HELIUS_RPC_URL:
        return [], "helius_not_configured"
    if not pool_address:
        return [], "no_pool_address"

    def _rpc(method: str, params: list) -> Any:
        """Return the `result` payload regardless of which path served it."""
        if rpc is not None:
            try:
                return rpc.call(method, params)
            except Exception as e:
                log.warning("volauth shared rpc %s error: %s", method, e)
                return None
        env = _post_helius(method, params)
        return env.get("result") if env else None

    sigs = _rpc(
        "getSignaturesForAddress",
        [pool_address, {"limit": min(limit, 1000)}],
    )
    if sigs is None:
        return [], "signatures_rpc_failed"
    if not isinstance(sigs, list) or not sigs:
        return [], "no_signatures"

    sigs = [s for s in sigs if isinstance(s, dict) and s.get("signature") and not s.get("err")]
    sigs = sigs[:MAX_TX_FETCHES]

    swaps: List[Swap] = []
    for s in sigs:
        sig = s.get("signature")
        tx = _rpc(
            "getTransaction",
            [
                sig,
                {
                    "encoding": "jsonParsed",
                    "maxSupportedTransactionVersion": 0,
                    "commitment": "confirmed",
                },
            ],
        )
        if not isinstance(tx, dict):
            continue
        sw = _parse_swap(tx, pool_address, mint)
        if sw is not None and sw.sol_amount > 0:
            swaps.append(sw)
    return swaps, None


# ---------------------------------------------------------------------------
# Sub-scores
# ---------------------------------------------------------------------------


def _coef_of_variation(values: List[float]) -> Optional[float]:
    n = len(values)
    if n < 2:
        return None
    mean = sum(values) / n
    if mean == 0:
        return None
    var = sum((v - mean) ** 2 for v in values) / n
    return math.sqrt(var) / mean


def score_buy_sell_symmetry(swaps: List[Swap]) -> SubScore:
    """Score = 100 * (1 - 2*|buys/n - 0.5|).
    Perfect 50/50 split -> 100. 100/0 split -> 0.
    """
    n = len(swaps)
    buys = sum(1 for s in swaps if s.side == "buy")
    sells = sum(1 for s in swaps if s.side == "sell")
    total = buys + sells
    if total < 5:
        return SubScore(
            name="buy_sell_symmetry",
            score=0.0,
            weight=WEIGHTS["buy_sell_symmetry"],
            finding="Not enough swaps to evaluate buy/sell symmetry.",
            skipped=True,
        )
    buy_share = buys / total
    # Score peaks at buy_share=0.5
    symmetry = 1.0 - 2.0 * abs(buy_share - 0.5)
    score = max(0.0, min(100.0, symmetry * 100.0))
    finding = (
        f"Buy/sell split is {buys}/{sells} ({buy_share*100:.0f}% buys). "
        + (
            "Suspiciously balanced — wash bots round-trip in roughly even ratios."
            if symmetry > 0.85 else
            "Healthy lopsided flow — looks organic."
            if symmetry < 0.5 else
            "Moderately balanced — not a strong signal either way."
        )
    )
    return SubScore(
        name="buy_sell_symmetry",
        score=score,
        weight=WEIGHTS["buy_sell_symmetry"],
        finding=finding,
        metric=symmetry,
    )


def score_tx_size_dispersion(swaps: List[Swap]) -> SubScore:
    """Score from coefficient of variation of swap SOL amounts.
    CV <= 0.15  -> 100 (near-identical sizes, bot-like)
    CV >= 1.0   -> 0   (wide spread, organic)
    Linear in between.
    """
    sols = [s.sol_amount for s in swaps if s.sol_amount > 0]
    cv = _coef_of_variation(sols)
    if cv is None:
        return SubScore(
            name="tx_size_dispersion",
            score=0.0,
            weight=WEIGHTS["tx_size_dispersion"],
            finding="Not enough size variance data to evaluate.",
            skipped=True,
        )
    # Map CV into 0..100 (higher score = lower CV).
    if cv <= 0.15:
        score = 100.0
    elif cv >= 1.0:
        score = 0.0
    else:
        score = (1.0 - (cv - 0.15) / (1.0 - 0.15)) * 100.0
    finding = (
        f"Swap-size CV = {cv:.2f}. "
        + (
            "Sizes are nearly identical across swaps — strong bot signature."
            if cv <= 0.20 else
            "Sizes look reasonably varied — typical organic flow."
            if cv >= 0.7 else
            "Sizes are clustered but not flatlined — partial automation possible."
        )
    )
    return SubScore(
        name="tx_size_dispersion",
        score=max(0.0, min(100.0, score)),
        weight=WEIGHTS["tx_size_dispersion"],
        finding=finding,
        metric=cv,
    )


def score_wallet_concentration(swaps: List[Swap]) -> SubScore:
    """Score from share of swaps controlled by the top-5 signers."""
    signers = [s.signer for s in swaps if s.signer]
    if len(signers) < 5:
        return SubScore(
            name="wallet_concentration",
            score=0.0,
            weight=WEIGHTS["wallet_concentration"],
            finding="Too few distinct swaps to evaluate wallet concentration.",
            skipped=True,
        )
    counts: Dict[str, int] = {}
    for s in signers:
        counts[s] = counts.get(s, 0) + 1
    top5_share = sum(sorted(counts.values(), reverse=True)[:5]) / len(signers)
    # Map: <= 30%  -> 0, >= 90% -> 100, linear in between.
    if top5_share <= 0.30:
        score = 0.0
    elif top5_share >= 0.90:
        score = 100.0
    else:
        score = (top5_share - 0.30) / (0.90 - 0.30) * 100.0
    unique = len(counts)
    finding = (
        f"Top-5 wallets drove {top5_share*100:.0f}% of {len(signers)} swaps "
        f"({unique} unique signers). "
        + (
            "Most flow comes from a tiny set of wallets — classic wash farm shape."
            if top5_share >= 0.70 else
            "Healthy wallet diversity — flow looks distributed."
            if top5_share <= 0.40 else
            "Moderate concentration — not conclusive on its own."
        )
    )
    return SubScore(
        name="wallet_concentration",
        score=max(0.0, min(100.0, score)),
        weight=WEIGHTS["wallet_concentration"],
        finding=finding,
        metric=top5_share,
    )


def score_time_clustering(swaps: List[Swap]) -> SubScore:
    """Coefficient of variation of inter-arrival times.
    Lower CV => more metronome => more bot-like.
    """
    times = sorted(s.block_time for s in swaps if isinstance(s.block_time, int))
    if len(times) < 6:
        return SubScore(
            name="time_clustering",
            score=0.0,
            weight=WEIGHTS["time_clustering"],
            finding="Not enough swaps to evaluate timing pattern.",
            skipped=True,
        )
    gaps = [t2 - t1 for t1, t2 in zip(times, times[1:]) if t2 > t1]
    cv = _coef_of_variation(gaps)
    if cv is None:
        return SubScore(
            name="time_clustering",
            score=0.0,
            weight=WEIGHTS["time_clustering"],
            finding="Inter-arrival data degenerate.",
            skipped=True,
        )
    # Map CV: <= 0.3 -> 100, >= 1.5 -> 0
    if cv <= 0.3:
        score = 100.0
    elif cv >= 1.5:
        score = 0.0
    else:
        score = (1.0 - (cv - 0.3) / (1.5 - 0.3)) * 100.0
    finding = (
        f"Inter-arrival CV = {cv:.2f}. "
        + (
            "Swaps fire on a regular cadence — bot-driven."
            if cv <= 0.4 else
            "Timing is bursty and irregular — organic-looking."
            if cv >= 1.2 else
            "Timing is somewhat periodic — possible automation."
        )
    )
    return SubScore(
        name="time_clustering",
        score=max(0.0, min(100.0, score)),
        weight=WEIGHTS["time_clustering"],
        finding=finding,
        metric=cv,
    )


def score_volume_liquidity_ratio(
    total_volume_24h_usd: float,
    total_liquidity_usd: float,
) -> SubScore:
    """Pure DexScreener heuristic — does NOT need Helius.
    Real small-cap tokens cannot sustain 10x+ daily turnover. We map:
        ratio <= 2  -> 0
        ratio == 5  -> 50
        ratio >= 10 -> 100
    Linear between anchors; clamps outside.
    """
    if total_liquidity_usd <= 0 or total_volume_24h_usd < 0:
        return SubScore(
            name="volume_liquidity_ratio",
            score=0.0,
            weight=WEIGHTS["volume_liquidity_ratio"],
            finding="Liquidity not reported by DexScreener — ratio unavailable.",
            skipped=True,
        )
    ratio = total_volume_24h_usd / total_liquidity_usd
    if ratio <= 2:
        score = 0.0
    elif ratio >= 10:
        score = 100.0
    elif ratio <= 5:
        # 2 -> 0, 5 -> 50
        score = (ratio - 2) / (5 - 2) * 50.0
    else:
        # 5 -> 50, 10 -> 100
        score = 50.0 + (ratio - 5) / (10 - 5) * 50.0
    finding = (
        f"24h volume / liquidity = {ratio:.1f}x "
        f"(${total_volume_24h_usd:,.0f} vs ${total_liquidity_usd:,.0f}). "
        + (
            "Turnover well above what an organic pool of this size can sustain — likely wash."
            if ratio >= 8 else
            "Turnover is within plausible organic range."
            if ratio <= 3 else
            "Elevated turnover — borderline; cross-check holders + size dispersion."
        )
    )
    return SubScore(
        name="volume_liquidity_ratio",
        score=max(0.0, min(100.0, score)),
        weight=WEIGHTS["volume_liquidity_ratio"],
        finding=finding,
        metric=ratio,
    )


# ---------------------------------------------------------------------------
# Aggregation
# ---------------------------------------------------------------------------


def _band(score: float) -> Tuple[str, str]:
    if score <= BAND_ORGANIC_MAX:
        return "organic", "🧑"
    if score <= BAND_SUSPICIOUS_MAX:
        return "suspicious", "⚠️"
    return "likely_wash", "🤖"


def aggregate(sub_scores: List[SubScore]) -> Tuple[float, Dict[str, Any]]:
    """Compute weighted wash score over only the non-skipped sub-scores,
    renormalizing weights so the final score is always 0..100.
    """
    active = [s for s in sub_scores if not s.skipped]
    if not active:
        return 0.0, {"band": "unknown", "emoji": "❔", "active_weight": 0.0}
    total_w = sum(s.weight for s in active)
    weighted = sum(s.score * s.weight for s in active) / total_w if total_w > 0 else 0.0
    band, emoji = _band(weighted)
    return weighted, {
        "band": band,
        "emoji": emoji,
        "active_weight": total_w,
    }


def analyze(
    mint: str,
    dexscreener_block: Dict[str, Any],
    pair_address: Optional[str] = None,
    swaps: Optional[List[Swap]] = None,
    rpc: Optional[Any] = None,
) -> Dict[str, Any]:
    """Top-level entry. `swaps` is injectable for tests; in production we
    fetch from Helius when None.

    Returns a dict suitable to embed under report["volume_authenticity"]:
        {
          ok: bool,
          confidence: "high" | "low" | "unavailable",
          skipped_reason: str | None,
          score: float,             # 0..100
          band: "organic"|"suspicious"|"likely_wash"|"unknown",
          emoji: str,
          sub_scores: [ {...}, ... ],
          sample: { swaps_inspected, unique_signers, total_sol, started_at, ended_at },
          weights: {...},
          generated_at: int,
        }
    """
    started = time.time()
    dex = dexscreener_block or {}
    total_vol = float(dex.get("total_volume_24h") or 0)
    total_liq = float(dex.get("total_liquidity_usd") or 0)

    # Resolve pair address if caller didn't pass one explicitly.
    if not pair_address:
        primary = dex.get("primary_pair") or {}
        pair_address = primary.get("pairAddress") or primary.get("pair_address") or ""

    # Sub-score 5 always available if liquidity > 0.
    sub_vol_liq = score_volume_liquidity_ratio(total_vol, total_liq)

    skipped_reason: Optional[str] = None
    if swaps is None:
        swaps, skipped_reason = fetch_recent_swaps(
            pair_address, mint, limit=SAMPLE_LIMIT, rpc=rpc)

    inspected = len(swaps or [])

    sub_scores: List[SubScore] = []
    if inspected >= MIN_INSPECTED_FOR_PER_SWAP:
        sub_scores.extend([
            score_buy_sell_symmetry(swaps),
            score_tx_size_dispersion(swaps),
            score_wallet_concentration(swaps),
            score_time_clustering(swaps),
        ])
        confidence = "high"
    else:
        # Build skipped placeholders so the UI can still render rows.
        for nm, w in [
            ("buy_sell_symmetry", WEIGHTS["buy_sell_symmetry"]),
            ("tx_size_dispersion", WEIGHTS["tx_size_dispersion"]),
            ("wallet_concentration", WEIGHTS["wallet_concentration"]),
            ("time_clustering", WEIGHTS["time_clustering"]),
        ]:
            reason = skipped_reason or f"only {inspected} swaps fetched (need {MIN_INSPECTED_FOR_PER_SWAP})"
            sub_scores.append(SubScore(
                name=nm, score=0.0, weight=w,
                finding=f"Insufficient data — {reason}.",
                skipped=True,
            ))
        confidence = "low"

    sub_scores.append(sub_vol_liq)

    # If even sub-score 5 was skipped AND we have no per-swap data, mark
    # unavailable so the UI hides the headline.
    if all(s.skipped for s in sub_scores):
        return {
            "ok": False,
            "confidence": "unavailable",
            "skipped_reason": skipped_reason or "no_data",
            "score": None,
            "band": "unknown",
            "emoji": "❔",
            "sub_scores": [s.as_dict() for s in sub_scores],
            "sample": {
                "swaps_inspected": inspected,
                "unique_signers": 0,
                "total_sol": 0.0,
            },
            "weights": WEIGHTS,
            "generated_at": int(started),
        }

    score, meta = aggregate(sub_scores)

    unique_signers = len({s.signer for s in (swaps or []) if s.signer})
    total_sol = sum(s.sol_amount for s in (swaps or []))

    return {
        "ok": True,
        "confidence": confidence,
        "skipped_reason": skipped_reason,
        "score": round(score, 1),
        "band": meta["band"],
        "emoji": meta["emoji"],
        "sub_scores": [s.as_dict() for s in sub_scores],
        "sample": {
            "swaps_inspected": inspected,
            "unique_signers": unique_signers,
            "total_sol": round(total_sol, 4),
            "pair_address": pair_address,
        },
        "weights": WEIGHTS,
        "generated_at": int(started),
    }


__all__ = [
    "Swap", "SubScore",
    "score_buy_sell_symmetry",
    "score_tx_size_dispersion",
    "score_wallet_concentration",
    "score_time_clustering",
    "score_volume_liquidity_ratio",
    "aggregate", "analyze", "fetch_recent_swaps",
    "WEIGHTS", "SAMPLE_LIMIT", "MIN_INSPECTED_FOR_PER_SWAP",
]
