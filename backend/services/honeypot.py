"""Honeypot detection via Jupiter v6 quote simulation + Helius on-chain evidence.

Strategy:
1. Quote a small SOL -> token buy via Jupiter v6.
2. Quote the resulting token -> SOL sell.
3. Compute round-trip loss. If the sell route fails entirely, or loss is
   extreme, flag as honeypot. Moderate loss → suspicious. Otherwise safe.

Fallback ladder for tokens that don't quote on the first try:
- Retry with a smaller buy size (0.01 SOL after 0.1 SOL).
- Retry filtering Jupiter to the specific DEX(es) DexScreener says the token
  actually trades on, with onlyDirectRoutes=true.
- If Jupiter still has no buy route, fall back to **Helius on-chain evidence**:
  inspect recent transactions on the DexScreener pool address and look for
  successful sells (token IN to pool / SOL OUT of pool) within the last few
  minutes. If real sells happened, mark `safe` (with `via_helius_evidence`),
  otherwise classify as `unverified_but_tradeable`.

We also fold in a couple of cheap on-chain heuristics that are already
available on `report` (no extra RPC calls): freeze authority still set,
and extreme single-wallet concentration.
"""
from __future__ import annotations

import logging
import os
import time
from typing import Any, Callable, Dict, List, Optional, Tuple

import httpx

# A "caller" is just (method, params) -> result. The scanner injects its
# shared failover+cached SharedRpc.call so honeypot's on-chain evidence reuses
# the same client/cache as the rest of the scan; absent that we fall back to
# the single-endpoint Helius client below.
Caller = Callable[[str, list], Any]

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

# Helius RPC config — used to verify tradeability on-chain when Jupiter has no
# route yet. Set HELIUS_API_KEY in the environment.
_HELIUS_API_KEY = os.environ.get("HELIUS_API_KEY", "")
HELIUS_RPC_URL = (
    f"https://mainnet.helius-rpc.com/?api-key={_HELIUS_API_KEY}"
    if _HELIUS_API_KEY
    else ""
)
# How recently a sell must have occurred to count as evidence.
HELIUS_SELLS_LOOKBACK_SECONDS = 30 * 60       # 30 minutes
# How many signatures to pull from the pool address (covers a few minutes of
# very active pools).
HELIUS_SIGNATURE_LIMIT = 25
# Minimum number of distinct successful sells in the lookback window to mark
# the token as `safe` via Helius evidence.
HELIUS_MIN_RECENT_SELLS = 1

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


def _post_helius(method: str, params: list) -> Optional[Dict[str, Any]]:
    """Single-endpoint JSON-RPC POST to Helius. Returns the `result` field or
    None on any error. Kept defensive — honeypot detection must never crash
    the scanner."""
    if not HELIUS_RPC_URL:
        return None
    body = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params}
    try:
        with httpx.Client(timeout=10.0) as c:
            r = c.post(
                HELIUS_RPC_URL,
                json=body,
                headers={"Content-Type": "application/json"},
            )
        if r.status_code >= 400:
            log.warning("helius %s http %s: %s", method, r.status_code, r.text[:200])
            return None
        data = r.json()
    except Exception as e:
        log.warning("helius %s error: %s", method, e)
        return None
    if not isinstance(data, dict) or "result" not in data:
        return None
    return data


def _looks_like_sell(
    tx: Dict[str, Any],
    pool_address: str,
    mint: str,
) -> bool:
    """Return True iff this parsed transaction shows a successful swap that
    sent `mint` tokens INTO the pool and SOL/WSOL OUT of the pool — i.e. a user
    successfully sold the token. We rely on token balance deltas which are
    DEX-agnostic and resilient to instruction layout changes.
    """
    meta = (tx or {}).get("meta") or {}
    if meta.get("err") is not None:
        return False
    pre = meta.get("preTokenBalances") or []
    post = meta.get("postTokenBalances") or []
    # Map (owner, mint) -> ui amount (float). Use uiTokenAmount.uiAmount when
    # available, else fall back to amount / 10**decimals.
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

    def _to_map(rows: List[Dict[str, Any]]) -> Dict[Tuple[str, str], float]:
        m: Dict[Tuple[str, str], float] = {}
        for r in rows:
            owner = r.get("owner") or ""
            row_mint = r.get("mint") or ""
            if not owner or not row_mint:
                continue
            m[(owner, row_mint)] = _row_amount(r)
        return m

    pre_map = _to_map(pre)
    post_map = _to_map(post)

    # Pool delta for the target mint: positive = mint flowed INTO pool = sell.
    pool_mint_delta = post_map.get((pool_address, mint), 0.0) - pre_map.get((pool_address, mint), 0.0)
    if pool_mint_delta <= 0:
        return False

    # Pool delta for WSOL: negative = SOL flowed OUT of pool to user = sell.
    pool_wsol_delta = (
        post_map.get((pool_address, WSOL_MINT), 0.0)
        - pre_map.get((pool_address, WSOL_MINT), 0.0)
    )
    if pool_wsol_delta < 0:
        return True

    # WSOL leg may settle via native SOL balance instead of WSOL token account.
    # Check pre/postBalances for the pool address.
    keys_list = (tx.get("transaction") or {}).get("message", {}).get("accountKeys") or []
    # accountKeys may be objects {pubkey,...} or strings depending on encoding.
    norm_keys = [
        (k.get("pubkey") if isinstance(k, dict) else k) for k in keys_list
    ]
    if pool_address in norm_keys:
        idx = norm_keys.index(pool_address)
        pre_bal = (meta.get("preBalances") or [None] * (idx + 1))[idx] or 0
        post_bal = (meta.get("postBalances") or [None] * (idx + 1))[idx] or 0
        # Pool sent SOL out → its native balance went DOWN.
        if post_bal < pre_bal:
            # Sanity: difference should be more than a typical rent/fee delta
            # (5_000 lamports). Anything > 0.0005 SOL is a real transfer.
            if (pre_bal - post_bal) > 500_000:
                return True

    return False


def helius_sells_evidence(
    mint: str,
    pool_address: str,
    lookback_seconds: int = HELIUS_SELLS_LOOKBACK_SECONDS,
    signature_limit: int = HELIUS_SIGNATURE_LIMIT,
    caller: Optional[Caller] = None,
) -> Dict[str, Any]:
    """Inspect recent on-chain activity at `pool_address` and count successful
    sells of `mint` in the last `lookback_seconds`.

    When `caller` is supplied (the scanner's shared failover RPC), all RPC
    happens through it — reusing the per-scan client + cache and falling over
    across endpoints. Without it we use the single-endpoint Helius client,
    which requires HELIUS_API_KEY.

    Returns:
      {
        ok: bool,                    # RPC reachable + responded
        recent_sells: int,           # count of successful sells in window
        newest_sell_age_seconds: int | None,
        oldest_signature_age_seconds: int | None,
        sampled: int,                # how many txs we inspected
        skipped_reason: str | None,  # why we returned ok=False
      }
    """
    out: Dict[str, Any] = {
        "ok": False,
        "recent_sells": 0,
        "newest_sell_age_seconds": None,
        "oldest_signature_age_seconds": None,
        "sampled": 0,
        "skipped_reason": None,
    }
    if caller is None and not HELIUS_RPC_URL:
        out["skipped_reason"] = "helius_not_configured"
        return out
    if not pool_address:
        out["skipped_reason"] = "no_pool_address"
        return out

    def _rpc(method: str, params: list) -> Any:
        """Return the `result` payload regardless of which path served it.
        The shared caller returns `result` directly; `_post_helius` wraps it
        in the full JSON-RPC envelope, so unwrap that here."""
        if caller is not None:
            try:
                return caller(method, params)
            except Exception as e:
                log.warning("shared rpc %s error: %s", method, e)
                return None
        env = _post_helius(method, params)
        return env.get("result") if env else None

    sigs = _rpc(
        "getSignaturesForAddress",
        [pool_address, {"limit": signature_limit}],
    )
    if sigs is None:
        out["skipped_reason"] = "signatures_rpc_failed"
        return out
    if not isinstance(sigs, list) or not sigs:
        out["ok"] = True
        out["skipped_reason"] = "no_signatures"
        return out

    now = int(time.time())
    # Pre-filter by blockTime to avoid pulling old, irrelevant transactions.
    recent_sigs: List[str] = []
    oldest_age: Optional[int] = None
    for s in sigs:
        bt = s.get("blockTime")
        if not isinstance(bt, int):
            continue
        age = now - bt
        oldest_age = age if oldest_age is None else max(oldest_age, age)
        # Skip failed transactions outright.
        if s.get("err"):
            continue
        if age <= lookback_seconds:
            recent_sigs.append(s.get("signature"))
    out["oldest_signature_age_seconds"] = oldest_age

    if not recent_sigs:
        out["ok"] = True
        return out

    # Cap how many transactions we actually fetch to limit credit burn.
    recent_sigs = [s for s in recent_sigs if s][:signature_limit]

    newest_sell_age: Optional[int] = None
    sells = 0
    for sig in recent_sigs:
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
        out["sampled"] += 1
        if not _looks_like_sell(tx, pool_address, mint):
            continue
        sells += 1
        bt = tx.get("blockTime")
        if isinstance(bt, int):
            age = now - bt
            newest_sell_age = age if newest_sell_age is None else min(newest_sell_age, age)

    out["ok"] = True
    out["recent_sells"] = sells
    out["newest_sell_age_seconds"] = newest_sell_age
    return out


def _humanize_age(seconds: float) -> str:
    """Render a small duration in a human-friendly way for alert text."""
    try:
        s = max(0, int(seconds))
    except (TypeError, ValueError):
        return "a few minutes"
    if s < 90:
        return f"{s}s"
    minutes = s // 60
    if minutes < 60:
        return f"{minutes} min"
    hours = minutes // 60
    return f"{hours}h"


def _deepest_pair(report: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """Return the DexScreener pair with the highest USD liquidity, or None."""
    dex = report.get("dexscreener") or {}
    pairs = dex.get("pairs") or []
    if not pairs:
        return None
    ranked = sorted(
        pairs,
        key=lambda p: float(((p or {}).get("liquidity") or {}).get("usd") or 0),
        reverse=True,
    )
    return ranked[0] if ranked else None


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
    rpc: Optional[Any] = None,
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
        # Populated when we fall back to Helius on-chain evidence because
        # Jupiter had no route. Stays None on the happy path.
        "helius_evidence": None,
    }

    with httpx.Client() as client:
        ladder = _try_buy_with_fallbacks(client, mint, report)
        buy = ladder["buy"]

        if not buy:
            # No buy route on any size or DEX filter. Before falling back to
            # the soft "unverified_but_tradeable" verdict, ask Helius whether
            # real wallets have sold this token through the pool recently.
            pair = _deepest_pair(report) or {}
            pool_address = pair.get("pairAddress") or ""
            caller = rpc.call if rpc is not None else None
            evidence = helius_sells_evidence(mint, pool_address, caller=caller)
            out["strategy"] = "helius-evidence"
            out["helius_evidence"] = evidence

            if evidence.get("ok") and evidence.get("recent_sells", 0) >= HELIUS_MIN_RECENT_SELLS:
                # Real users successfully sold inside the lookback window —
                # this is on-chain proof the token is tradeable.
                out["verdict"] = "safe"
                out["can_sell"] = True
                age = evidence.get("newest_sell_age_seconds")
                count = evidence.get("recent_sells")
                if isinstance(age, (int, float)) and age >= 0:
                    reasons.append(
                        f"Helius confirms {count} successful sell"
                        f"{'s' if count != 1 else ''} at this pool in the last "
                        f"{_humanize_age(age)} — token is tradeable on-chain even "
                        f"though Jupiter has no route yet."
                    )
                else:
                    reasons.append(
                        f"Helius confirms {count} successful recent sell"
                        f"{'s' if count != 1 else ''} at this pool — token is "
                        f"tradeable on-chain even though Jupiter has no route yet."
                    )
                return _augment_with_heuristics(out, report)

            if _dexscreener_says_tradeable(report):
                out["verdict"] = "unverified_but_tradeable"
                if evidence.get("skipped_reason") == "helius_not_configured":
                    reasons.append(
                        "Jupiter has no route and Helius is not configured — "
                        "DexScreener shows liquidity but the sell side is unverified."
                    )
                elif evidence.get("ok") and evidence.get("sampled", 0) > 0:
                    reasons.append(
                        f"Jupiter has no route and Helius saw "
                        f"{evidence.get('sampled')} recent pool transactions but "
                        f"no successful sells — verify the sell side manually."
                    )
                else:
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
        # The Helius-evidence path also lands here, but with strategy set to
        # "helius-evidence" and no Jupiter loss number — render a tailored line.
        if (honeypot or {}).get("strategy") == "helius-evidence":
            ev = honeypot.get("helius_evidence") or {}
            count = ev.get("recent_sells") or 0
            age = ev.get("newest_sell_age_seconds")
            if isinstance(age, (int, float)):
                detail = (
                    f"On-chain sells confirmed by Helius ({count} in the last "
                    f"{_humanize_age(age)}) — sell side is real."
                )
            else:
                detail = (
                    f"On-chain sells confirmed by Helius ({count} recent) — "
                    f"sell side is real."
                )
            return {"status": "pass", "detail": detail}
        detail = (
            f"Sell route healthy ({loss:.1f}% round-trip loss)."
            if isinstance(loss, (int, float))
            else "Sell route healthy."
        )
        return {"status": "pass", "detail": detail}

    if verdict == "unverified_but_tradeable":
        ev = (honeypot or {}).get("helius_evidence") or {}
        if ev.get("ok") and ev.get("sampled", 0) > 0 and ev.get("recent_sells", 0) == 0:
            detail = (
                f"Helius saw {ev.get('sampled')} recent pool transactions but "
                f"no successful sells — verify the sell side manually before trading."
            )
        elif ev.get("skipped_reason") == "helius_not_configured":
            detail = (
                "Not yet quotable on Jupiter and Helius is not configured — "
                "verify the sell side manually before trading."
            )
        else:
            detail = (
                "Not yet quotable on Jupiter, but DexScreener shows a real "
                "market — verify the sell side manually before trading."
            )
        return {"status": "warn", "detail": detail}

    # unknown
    return {
        "status": "unknown",
        "detail": (
            "Honeypot check inconclusive — no Jupiter quote and no significant "
            "DexScreener market yet."
        ),
    }
