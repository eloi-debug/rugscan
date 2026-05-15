"""Honeypot detection via Jupiter v6 quote simulation.

Strategy (cost-free, no API key required):
1. Quote a small SOL -> token buy via Jupiter v6.
2. Quote the resulting token -> SOL sell.
3. Compute round-trip loss. If the sell route fails entirely, or loss is
   extreme, flag as honeypot. Moderate loss → suspicious. Otherwise safe.

Fallback ladder for tokens that don't quote on the first try:
- Retry with a smaller buy size (0.01 SOL after 0.1 SOL).
- Retry filtering Jupiter to the specific DEX(es) DexScreener says the token
  actually trades on, with onlyDirectRoutes=true.
- If after all retries Jupiter still has no buy route BUT DexScreener shows a
  real market (>= $1k liquidity OR >= $1k 24h volume), classify as
  `unverified_but_tradeable` instead of plain `unknown`.

We also fold in a couple of cheap on-chain heuristics that are already
available on `report` (no extra RPC calls): freeze authority still set,
and extreme single-wallet concentration.
"""
from __future__ import annotations

import logging
import os
from typing import Any, Dict, List, Optional

import httpx

log = logging.getLogger("rugscan.honeypot")

# Jupiter v6 public quote API — free, no key.
JUPITER_QUOTE_URL = os.environ.get(
    "JUPITER_QUOTE_URL", "https://quote-api.jup.ag/v6/quote"
)

# Native SOL mint (wrapped SOL).
WSOL_MINT = "So11111111111111111111111111111111111111112"

# Test buy sizes tried in order (lamports). 0.1 SOL → 0.01 SOL.
DEFAULT_TEST_LAMPORTS = 100_000_000
FALLBACK_TEST_LAMPORTS = 10_000_000

# Allow generous slippage for the simulation so legit volatile tokens don't trip.
QUOTE_SLIPPAGE_BPS = 1500  # 15%

# Conservative thresholds (per user choice).
HONEYPOT_LOSS_THRESHOLD = 0.80   # >=80% round-trip loss → honeypot
SUSPICIOUS_LOSS_THRESHOLD = 0.30  # 30-80% → suspicious

# DexScreener thresholds for "real market" check.
TRADEABLE_MIN_LIQUIDITY_USD = 1_000.0
TRADEABLE_MIN_VOLUME_24H_USD = 1_000.0

# DexScreener dexId → Jupiter `dexes=` label(s). Multiple labels per DEX
# family are passed comma-separated so Jupiter considers every variant.
DEX_LABEL_MAP: Dict[str, List[str]] = {
    "raydium": ["Raydium", "Raydium CLMM", "Raydium CP"],
    "orca": ["Whirlpool", "Orca V2", "Orca V1"],
    "meteora": ["Meteora", "Meteora DLMM"],
    "pumpfun": ["Pumpfun AMM", "Pumpfun Bonding Curve"],
    "pump-fun": ["Pumpfun AMM", "Pumpfun Bonding Curve"],
    "phoenix": ["Phoenix"],
    "lifinity": ["Lifinity V2", "Lifinity V1"],
    "saber": ["Saber", "Saber (Decimals)"],
    "fluxbeam": ["FluxBeam"],
    "aldrin": ["Aldrin", "Aldrin V2"],
    "bonkswap": ["Bonkswap"],
    "dexlab": ["Dexlab"],
    "goosefx": ["GooseFX"],
    "crema": ["Crema"],
    "cropper": ["Cropper", "Cropper Legacy"],
    "invariant": ["Invariant"],
    "openbook": ["Openbook", "OpenBook V2"],
}


def _quote(
    client: httpx.Client,
    input_mint: str,
    output_mint: str,
    amount: int,
    dexes: Optional[List[str]] = None,
    only_direct_routes: bool = False,
) -> Optional[Dict[str, Any]]:
    """Fetch a Jupiter v6 quote. Returns None if no route or HTTP error."""
    params: Dict[str, str] = {
        "inputMint": input_mint,
        "outputMint": output_mint,
        "amount": str(amount),
        "slippageBps": str(QUOTE_SLIPPAGE_BPS),
        "onlyDirectRoutes": "true" if only_direct_routes else "false",
        "swapMode": "ExactIn",
    }
    if dexes:
        # Jupiter expects comma-separated labels in the `dexes` param.
        params["dexes"] = ",".join(dexes)
    try:
        r = client.get(JUPITER_QUOTE_URL, params=params, timeout=10.0)
    except (httpx.ReadTimeout, httpx.ConnectTimeout, httpx.HTTPError) as e:
        log.warning("jupiter quote network error: %s", e)
        return None
    if r.status_code == 404:
        # Jupiter returns 404 (or 400) when no route exists.
        return None
    if r.status_code >= 400:
        log.warning("jupiter quote http %s: %s", r.status_code, r.text[:200])
        return None
    try:
        data = r.json()
    except Exception:
        return None
    if not isinstance(data, dict) or "outAmount" not in data:
        return None
    return data


def _dex_labels_from_dexscreener(report: Dict[str, Any]) -> List[str]:
    """Extract DEX labels Jupiter should try, based on where DexScreener says
    the token actually trades. Returns at most ~6 labels, prioritized by
    pair liquidity."""
    dex = report.get("dexscreener") or {}
    pairs = dex.get("pairs") or []
    # Sort pairs by USD liquidity desc so we prioritize the deepest market.
    ranked: List[Dict[str, Any]] = sorted(
        pairs,
        key=lambda p: float(((p or {}).get("liquidity") or {}).get("usd") or 0),
        reverse=True,
    )
    labels: List[str] = []
    seen: set = set()
    for p in ranked:
        dex_id = (p or {}).get("dexId")
        if not dex_id:
            continue
        mapped = DEX_LABEL_MAP.get(dex_id.lower())
        if not mapped:
            continue
        for lbl in mapped:
            if lbl not in seen:
                labels.append(lbl)
                seen.add(lbl)
        if len(labels) >= 6:
            break
    return labels


def _dexscreener_says_tradeable(report: Dict[str, Any]) -> bool:
    """Cheap heuristic: a real market exists on at least one Solana DEX."""
    dex = report.get("dexscreener") or {}
    try:
        liq = float(dex.get("total_liquidity_usd") or 0)
        vol = float(dex.get("total_volume_24h") or 0)
    except (TypeError, ValueError):
        liq = vol = 0.0
    return liq >= TRADEABLE_MIN_LIQUIDITY_USD or vol >= TRADEABLE_MIN_VOLUME_24H_USD


def _try_buy_with_fallbacks(
    client: httpx.Client,
    mint: str,
    report: Dict[str, Any],
) -> Dict[str, Any]:
    """Run the buy-quote ladder. Returns:
      { buy, amount_used, strategy } if any attempt succeeded, else
      { buy: None, attempts: [...] } describing what was tried.
    """
    attempts: List[Dict[str, Any]] = []
    sizes = [DEFAULT_TEST_LAMPORTS, FALLBACK_TEST_LAMPORTS]
    dex_labels = _dex_labels_from_dexscreener(report)

    # 1) Default smart-routed buy at each size.
    for size in sizes:
        buy = _quote(client, WSOL_MINT, mint, size)
        attempts.append({
            "strategy": "smart",
            "amount": size,
            "ok": bool(buy),
        })
        if buy:
            return {"buy": buy, "amount_used": size, "strategy": "smart"}

    # 2) DexScreener-aware: restrict Jupiter to the DEX(es) DexScreener says
    # the token trades on, direct routes only.
    if dex_labels:
        for size in sizes:
            buy = _quote(
                client, WSOL_MINT, mint, size,
                dexes=dex_labels, only_direct_routes=True,
            )
            attempts.append({
                "strategy": "dexscreener-direct",
                "amount": size,
                "dexes": dex_labels,
                "ok": bool(buy),
            })
            if buy:
                return {
                    "buy": buy,
                    "amount_used": size,
                    "strategy": "dexscreener-direct",
                    "dexes": dex_labels,
                }

    return {"buy": None, "attempts": attempts, "dex_labels_tried": dex_labels}


def analyze_honeypot(
    mint: str,
    report: Dict[str, Any],
    test_lamports: int = DEFAULT_TEST_LAMPORTS,
) -> Dict[str, Any]:
    """Run honeypot analysis for `mint`.

    Returns a dict with:
      verdict:               'safe' | 'suspicious' | 'honeypot' |
                             'unverified_but_tradeable' | 'unknown'
      buy_out_amount:        token units received for the test buy (raw)
      sell_out_lamports:     SOL lamports received when selling those tokens back
      round_trip_loss_pct:   percentage lost over buy+sell (0-100)
      buy_price_impact_pct:  Jupiter-reported price impact on the buy side
      sell_price_impact_pct: Jupiter-reported price impact on the sell side
      can_sell:              bool — whether a sell route was found at all
      test_sol:              the SOL amount actually used for the buy
      strategy:              which retry strategy succeeded ('smart' | 'dexscreener-direct')
      reasons:               human-readable reasons supporting the verdict
    """
    reasons: List[str] = []
    out: Dict[str, Any] = {
        "verdict": "unknown",
        "buy_out_amount": None,
        "sell_out_lamports": None,
        "round_trip_loss_pct": None,
        "buy_price_impact_pct": None,
        "sell_price_impact_pct": None,
        "can_sell": None,
        "test_sol": test_lamports / 1e9,
        "strategy": None,
        "reasons": reasons,
    }

    with httpx.Client() as client:
        ladder = _try_buy_with_fallbacks(client, mint, report)
        buy = ladder["buy"]

        if not buy:
            # No buy route on any size or DEX filter.
            if _dexscreener_says_tradeable(report):
                out["verdict"] = "unverified_but_tradeable"
                reasons.append(
                    "Jupiter has no route, but DexScreener shows real liquidity "
                    "and/or 24h volume — token trades on a DEX Jupiter doesn't "
                    "route through (or is too new to be indexed)."
                )
            else:
                out["verdict"] = "unknown"
                reasons.append(
                    "No Jupiter buy route at 0.1 SOL or 0.01 SOL, and DexScreener "
                    "shows no significant market."
                )
            return _augment_with_heuristics(out, report)

        # We have a buy quote. Capture which strategy worked.
        amount_used = int(ladder["amount_used"])
        out["test_sol"] = amount_used / 1e9
        out["strategy"] = ladder["strategy"]
        if "dexes" in ladder:
            reasons.append(
                "Buy quote required DexScreener-aware retry on "
                f"{', '.join(ladder['dexes'])}."
            )

        try:
            buy_out = int(buy.get("outAmount") or 0)
        except (TypeError, ValueError):
            buy_out = 0
        out["buy_out_amount"] = buy_out
        try:
            out["buy_price_impact_pct"] = float(buy.get("priceImpactPct") or 0) * 100.0
        except (TypeError, ValueError):
            out["buy_price_impact_pct"] = None

        if buy_out <= 0:
            out["verdict"] = "unknown"
            reasons.append("Buy quote returned zero tokens.")
            return _augment_with_heuristics(out, report)

        # Sell-back simulation. Try smart routing first; if that fails AND we
        # used a DEX-filtered buy, retry the sell with the same DEX filter.
        sell = _quote(client, mint, WSOL_MINT, buy_out)
        if not sell and ladder.get("dexes"):
            sell = _quote(
                client, mint, WSOL_MINT, buy_out,
                dexes=ladder["dexes"], only_direct_routes=True,
            )
        if not sell:
            out["can_sell"] = False
            out["verdict"] = "honeypot"
            reasons.append(
                "Jupiter found no sell route — tokens cannot be swapped back to SOL."
            )
            return _augment_with_heuristics(out, report)

        out["can_sell"] = True
        try:
            sell_out = int(sell.get("outAmount") or 0)
        except (TypeError, ValueError):
            sell_out = 0
        out["sell_out_lamports"] = sell_out
        try:
            out["sell_price_impact_pct"] = float(sell.get("priceImpactPct") or 0) * 100.0
        except (TypeError, ValueError):
            out["sell_price_impact_pct"] = None

        if sell_out <= 0:
            out["verdict"] = "honeypot"
            reasons.append("Sell quote returned zero SOL — effective 100% loss.")
            return _augment_with_heuristics(out, report)

        loss = 1.0 - (sell_out / amount_used)
        loss_pct = max(0.0, min(100.0, loss * 100.0))
        out["round_trip_loss_pct"] = round(loss_pct, 2)

        if loss >= HONEYPOT_LOSS_THRESHOLD:
            out["verdict"] = "honeypot"
            reasons.append(
                f"Round-trip loss {loss_pct:.1f}% — selling returns almost no SOL."
            )
        elif loss >= SUSPICIOUS_LOSS_THRESHOLD:
            out["verdict"] = "suspicious"
            reasons.append(
                f"Round-trip loss {loss_pct:.1f}% — high tax or extreme slippage."
            )
        else:
            out["verdict"] = "safe"
            reasons.append(
                f"Round-trip loss {loss_pct:.1f}% — sell route healthy."
            )

    return _augment_with_heuristics(out, report)


def _augment_with_heuristics(out: Dict[str, Any], report: Dict[str, Any]) -> Dict[str, Any]:
    """Add lightweight on-chain heuristics that don't cost extra RPC."""
    reasons: List[str] = out["reasons"]

    mi = report.get("mint_info") or {}
    freeze_auth = mi.get("freeze_authority")
    if freeze_auth:
        reasons.append(
            "Freeze authority still set — owner can freeze transfers at any time."
        )
        # Don't downgrade a 'safe' verdict on freeze alone (handled by its own
        # check), but escalate 'unknown' to 'suspicious' if everything else
        # failed silently.
        if out["verdict"] == "unknown":
            out["verdict"] = "suspicious"

    holders = report.get("holders") or []
    try:
        supply = float(mi.get("supply") or 0)
    except Exception:
        supply = 0.0
    if holders and supply > 0:
        # Largest non-LP / non-burn holder
        for h in holders:
            label = h.get("label")
            if label in ("liquidity_pool", "burn"):
                continue
            try:
                pct = float(h.get("pct") or 0)
            except (TypeError, ValueError):
                pct = 0.0
            if pct >= 50:
                reasons.append(
                    f"Single wallet holds {pct:.1f}% of supply — extreme concentration."
                )
            break  # only consider the top wallet

    return out


def honeypot_check_payload(honeypot: Dict[str, Any]) -> Dict[str, Any]:
    """Translate the honeypot dict into RiskCheck-compatible fields.

    Returns {status, detail} ready to splice into a RiskCheck row.
    """
    verdict = (honeypot or {}).get("verdict") or "unknown"
    loss = honeypot.get("round_trip_loss_pct")
    can_sell = honeypot.get("can_sell")

    if verdict == "honeypot":
        if can_sell is False:
            detail = "Honeypot: no sell route exists on Jupiter."
        elif isinstance(loss, (int, float)):
            detail = f"Honeypot: {loss:.1f}% lost on a round-trip buy+sell."
        else:
            detail = "Honeypot detected by Jupiter quote simulation."
        return {"status": "fail", "detail": detail}

    if verdict == "suspicious":
        detail = (
            f"Suspicious: {loss:.1f}% round-trip loss — high tax or slippage."
            if isinstance(loss, (int, float))
            else "Suspicious sell behavior."
        )
        return {"status": "warn", "detail": detail}

    if verdict == "safe":
        detail = (
            f"Sell route healthy ({loss:.1f}% round-trip loss)."
            if isinstance(loss, (int, float))
            else "Sell route healthy."
        )
        return {"status": "pass", "detail": detail}

    if verdict == "unverified_but_tradeable":
        return {
            "status": "warn",
            "detail": (
                "Not yet quotable on Jupiter, but DexScreener shows a real "
                "market — verify the sell side manually before trading."
            ),
        }

    # unknown
    return {
        "status": "unknown",
        "detail": (
            "Honeypot check inconclusive — no Jupiter quote and no significant "
            "DexScreener market yet."
        ),
    }
