"""Honeypot detection via Jupiter v6 quote simulation.

Strategy (cost-free, no API key required):
1. Quote a small SOL -> token buy via Jupiter v6.
2. Quote the resulting token -> SOL sell.
3. Compute round-trip loss. If the sell route fails entirely, or loss is
   extreme, flag as honeypot. Moderate loss → suspicious. Otherwise safe.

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

# Test buy size: 0.1 SOL in lamports.
DEFAULT_TEST_LAMPORTS = 100_000_000

# Allow generous slippage for the simulation so legit volatile tokens don't trip.
QUOTE_SLIPPAGE_BPS = 1500  # 15%

# Conservative thresholds (per user choice).
HONEYPOT_LOSS_THRESHOLD = 0.80   # >=80% round-trip loss → honeypot
SUSPICIOUS_LOSS_THRESHOLD = 0.30  # 30-80% → suspicious


def _quote(
    client: httpx.Client,
    input_mint: str,
    output_mint: str,
    amount: int,
) -> Optional[Dict[str, Any]]:
    """Fetch a Jupiter v6 quote. Returns None if no route or HTTP error."""
    params = {
        "inputMint": input_mint,
        "outputMint": output_mint,
        "amount": str(amount),
        "slippageBps": str(QUOTE_SLIPPAGE_BPS),
        "onlyDirectRoutes": "false",
        "swapMode": "ExactIn",
    }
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


def analyze_honeypot(
    mint: str,
    report: Dict[str, Any],
    test_lamports: int = DEFAULT_TEST_LAMPORTS,
) -> Dict[str, Any]:
    """Run honeypot analysis for `mint`.

    Returns a dict with:
      verdict:               'safe' | 'suspicious' | 'honeypot' | 'unknown'
      buy_out_amount:        token units received for `test_lamports` SOL (raw)
      sell_out_lamports:     SOL lamports received when selling those tokens back
      round_trip_loss_pct:   percentage lost over buy+sell (0-100)
      buy_price_impact_pct:  Jupiter-reported price impact on the buy side
      sell_price_impact_pct: Jupiter-reported price impact on the sell side
      reasons:               list of human-readable reasons supporting the verdict
      can_sell:              bool — whether a sell route was found at all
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
        "reasons": reasons,
    }

    with httpx.Client() as client:
        buy = _quote(client, WSOL_MINT, mint, test_lamports)
        if not buy:
            out["verdict"] = "unknown"
            reasons.append("No Jupiter buy route — token may be too new or have no liquidity.")
            return _augment_with_heuristics(out, report)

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

        sell = _quote(client, mint, WSOL_MINT, buy_out)
        if not sell:
            out["can_sell"] = False
            out["verdict"] = "honeypot"
            reasons.append("Jupiter found no sell route — tokens cannot be swapped back to SOL.")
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

        loss = 1.0 - (sell_out / test_lamports)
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

    # unknown
    return {
        "status": "unknown",
        "detail": "Honeypot check inconclusive (no Jupiter quote available).",
    }
