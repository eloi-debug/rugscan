"""
Bundle / Cluster detection service — BRI (Bundle Risk Index)
Mirrors trench.bot's cluster methodology:
  - Temporal sync   (max 40 pts)
  - Shared funding  (max 50 pts)
  - Composition     (max 25 pts)
  - Behavioral      (max 20 pts)
  BRI = raw / 135 * 100  (capped per-component)
"""
from __future__ import annotations

import logging
import os
import time
from collections import defaultdict
from typing import Any, Dict, List, Optional, Tuple

import httpx

log = logging.getLogger("rugscan.bundle")

_DEFAULT_HELIUS = os.environ.get("HELIUS_API_KEY", "")
_HELIUS_BASE = "https://api.helius.xyz"
_RPC_URL = (
    f"https://mainnet.helius-rpc.com/?api-key={_DEFAULT_HELIUS}"
    if _DEFAULT_HELIUS
    else os.environ.get("SOLANA_RPC_URL", "https://api.mainnet-beta.solana.com")
)

HTTP_TIMEOUT = 20.0
TEMPORAL_WINDOW_SECS = 120       # wallets first-traded within 2 min = temporal cluster
FUNDING_HOPS = 3                 # max funding trace depth
FRESH_WALLET_MAX_TXS = 35        # wallets with fewer txs than this = "fresh"
FRESH_WALLET_MAX_AGE_SECS = 86400  # 24 h


# ---------------------------------------------------------------------------
# RPC helpers (single endpoint, minimal, separate from scanner.py)
# ---------------------------------------------------------------------------

def _rpc(client: httpx.Client, method: str, params: list) -> Any:
    body = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params}
    for attempt in range(3):
        try:
            r = client.post(_RPC_URL, json=body, timeout=HTTP_TIMEOUT,
                            headers={"Content-Type": "application/json"})
            if r.status_code == 429:
                time.sleep(1.5 * (attempt + 1))
                continue
            r.raise_for_status()
            data = r.json()
            if "error" in data:
                raise RuntimeError(f"RPC {method}: {data['error']}")
            return data.get("result")
        except httpx.HTTPError as e:
            if attempt == 2:
                raise
            time.sleep(0.8)


# ---------------------------------------------------------------------------
# Per-wallet enrichment
# ---------------------------------------------------------------------------

def _get_wallet_first_tx_time(client: httpx.Client, wallet: str) -> Optional[int]:
    """Return blockTime of the oldest transaction for this wallet."""
    before: Optional[str] = None
    oldest_time: Optional[int] = None
    for _ in range(6):
        params: List[Any] = [wallet, {"limit": 1000}]
        if before:
            params[1]["before"] = before
        try:
            sigs = _rpc(client, "getSignaturesForAddress", params) or []
        except Exception:
            break
        if not sigs:
            break
        last = sigs[-1]
        oldest_time = last.get("blockTime")
        if len(sigs) < 1000:
            break
        before = last["signature"]
    return oldest_time


def _get_wallet_tx_count(client: httpx.Client, wallet: str) -> int:
    """Approximate tx count (capped at 1000 for speed)."""
    try:
        sigs = _rpc(client, "getSignaturesForAddress", [wallet, {"limit": 1000}]) or []
        return len(sigs)
    except Exception:
        return 0


def _get_wallet_funder(client: httpx.Client, wallet: str) -> Tuple[Optional[str], Optional[int]]:
    """Return (funder_address, funding_blockTime) from the wallet's oldest tx."""
    try:
        sigs = _rpc(client, "getSignaturesForAddress",
                    [wallet, {"limit": 1}]) or []
        # Get oldest — walk to the last page quickly
        before = None
        oldest_sig = None
        oldest_time = None
        for _ in range(6):
            params: List[Any] = [wallet, {"limit": 1000}]
            if before:
                params[1]["before"] = before
            batch = _rpc(client, "getSignaturesForAddress", params) or []
            if not batch:
                break
            last = batch[-1]
            oldest_sig = last["signature"]
            oldest_time = last.get("blockTime")
            if len(batch) < 1000:
                break
            before = oldest_sig
        if not oldest_sig:
            return None, None
        tx = _rpc(client, "getTransaction",
                  [oldest_sig, {"encoding": "jsonParsed",
                                "maxSupportedTransactionVersion": 0}])
        if not tx:
            return None, oldest_time
        keys = (tx.get("transaction", {}).get("message", {})
                .get("accountKeys", []) or [])
        funder = None
        for k in keys:
            if isinstance(k, dict):
                if k.get("signer") and k.get("pubkey") != wallet:
                    funder = k["pubkey"]
                    break
            elif k != wallet:
                funder = k
                break
        return funder, oldest_time
    except Exception as e:
        log.debug("funder fetch failed for %s: %s", wallet, e)
        return None, None


def _trace_funder_chain(client: httpx.Client, wallet: str,
                        hops: int = FUNDING_HOPS) -> List[str]:
    """Return a list of funding ancestors up to `hops` levels deep."""
    chain: List[str] = []
    current = wallet
    seen = {wallet}
    for _ in range(hops):
        funder, _ = _get_wallet_funder(client, current)
        if not funder or funder in seen:
            break
        chain.append(funder)
        seen.add(funder)
        current = funder
    return chain


# ---------------------------------------------------------------------------
# Cluster builder
# ---------------------------------------------------------------------------

def _build_temporal_clusters(
        wallet_times: Dict[str, Optional[int]]) -> List[List[str]]:
    """Group wallets whose first-tx blockTime falls within TEMPORAL_WINDOW_SECS."""
    timed = [(w, t) for w, t in wallet_times.items() if t is not None]
    timed.sort(key=lambda x: x[1])
    clusters: List[List[str]] = []
    used: set = set()
    for i, (w, t) in enumerate(timed):
        if w in used:
            continue
        group = [w]
        for j in range(i + 1, len(timed)):
            w2, t2 = timed[j]
            if t2 - t <= TEMPORAL_WINDOW_SECS:
                if w2 not in used:
                    group.append(w2)
            else:
                break
        if len(group) >= 2:
            for g in group:
                used.add(g)
            clusters.append(group)
    return clusters


def _build_funding_clusters(
        wallet_funders: Dict[str, Optional[str]]) -> List[List[str]]:
    """Group wallets that share the same direct funder."""
    groups: Dict[str, List[str]] = defaultdict(list)
    for wallet, funder in wallet_funders.items():
        if funder:
            groups[funder].append(wallet)
    return [wallets for wallets in groups.values() if len(wallets) >= 2]


# ---------------------------------------------------------------------------
# BRI scorer
# ---------------------------------------------------------------------------

def _score_cluster(
    wallets: List[str],
    wallet_times: Dict[str, Optional[int]],
    wallet_funders: Dict[str, Optional[str]],
    wallet_tx_counts: Dict[str, int],
    wallet_first_times: Dict[str, Optional[int]],
    now_ts: int,
) -> Dict[str, Any]:
    n = len(wallets)

    # --- Temporal sync (max 40) ---
    timed = [wallet_times[w] for w in wallets if wallet_times.get(w)]
    temporal_ratio = 0.0
    if len(timed) >= 2:
        timed.sort()
        span = timed[-1] - timed[0]
        temporal_ratio = max(0.0, 1.0 - span / (TEMPORAL_WINDOW_SECS * 2))
    temporal_score = min(40, temporal_ratio * 40)

    # --- Shared funding (max 50) ---
    funders = [wallet_funders.get(w) for w in wallets]
    funder_counts: Dict[str, int] = defaultdict(int)
    for f in funders:
        if f:
            funder_counts[f] += 1
    top_shared = max(funder_counts.values()) if funder_counts else 0
    funding_ratio = top_shared / n if n else 0
    funding_score = min(50, funding_ratio * 50)

    # --- Composition — fresh wallets (max 25) ---
    fresh = sum(
        1 for w in wallets
        if (wallet_tx_counts.get(w, 999) < FRESH_WALLET_MAX_TXS
            or (wallet_first_times.get(w) and
                now_ts - wallet_first_times[w] < FRESH_WALLET_MAX_AGE_SECS))
    )
    composition_ratio = fresh / n if n else 0
    composition_score = min(25, composition_ratio * 25)

    # --- Behavioral — all same tx-count bracket (max 20) ---
    counts = [wallet_tx_counts.get(w, 0) for w in wallets]
    avg = sum(counts) / len(counts) if counts else 0
    variance = sum((c - avg) ** 2 for c in counts) / len(counts) if counts else 0
    behavioral_score = min(20, max(0, 20 - variance / 10))

    raw = temporal_score + funding_score + composition_score + behavioral_score
    bri = round(min(100.0, raw / 135 * 100), 1)

    if bri >= 70:
        tier = "VERY_HIGH"
    elif bri >= 40:
        tier = "HIGH"
    elif bri >= 20:
        tier = "MEDIUM"
    else:
        tier = "LOW"

    # Cluster type label
    has_temporal = temporal_ratio > 0.5
    has_funding = funding_ratio > 0.5
    if has_temporal and has_funding:
        cluster_type = "HYBRID_STRONG"
    elif temporal_ratio > 0.2 and funding_ratio > 0.2:
        cluster_type = "HYBRID_WEAK"
    elif has_temporal:
        cluster_type = "TEMPORAL_ONLY"
    elif has_funding:
        cluster_type = "FUNDING_ONLY"
    else:
        cluster_type = "BEHAVIORAL"

    top_funder = max(funder_counts, key=funder_counts.get) if funder_counts else None

    return {
        "wallets": wallets,
        "wallet_count": n,
        "bri": bri,
        "tier": tier,
        "type": cluster_type,
        "scores": {
            "temporal": round(temporal_score, 1),
            "funding": round(funding_score, 1),
            "composition": round(composition_score, 1),
            "behavioral": round(behavioral_score, 1),
        },
        "top_funder": top_funder,
        "fresh_wallet_count": fresh,
    }


# ---------------------------------------------------------------------------
# Main entrypoint
# ---------------------------------------------------------------------------

def analyze_bundles(
    holders: List[Dict[str, Any]],
    token_supply: float,
) -> Dict[str, Any]:
    """
    Given a list of holder dicts (address, amount, pct, label, owner),
    return a BRI report matching trench.bot's output structure.
    """
    # Only analyze real wallet holders (skip LP, burn addresses)
    wallet_holders = [
        h for h in holders
        if h.get("label") == "wallet" and h.get("address")
    ]
    # Cap at top 50 wallets for performance
    wallet_holders = wallet_holders[:50]
    wallets = [h["address"] for h in wallet_holders]

    if len(wallets) < 2:
        return _empty_report()

    now_ts = int(time.time())

    wallet_times: Dict[str, Optional[int]] = {}
    wallet_funders: Dict[str, Optional[str]] = {}
    wallet_tx_counts: Dict[str, int] = {}
    wallet_first_times: Dict[str, Optional[int]] = {}

    with httpx.Client() as client:
        for w in wallets:
            try:
                first_time = _get_wallet_first_tx_time(client, w)
                wallet_first_times[w] = first_time
                # Use first tx time as "activity start" for temporal clustering
                wallet_times[w] = first_time
            except Exception:
                wallet_times[w] = None
                wallet_first_times[w] = None

            try:
                funder, _ = _get_wallet_funder(client, w)
                wallet_funders[w] = funder
            except Exception:
                wallet_funders[w] = None

            try:
                wallet_tx_counts[w] = _get_wallet_tx_count(client, w)
            except Exception:
                wallet_tx_counts[w] = 0

    # Build clusters
    temporal_clusters = _build_temporal_clusters(wallet_times)
    funding_clusters = _build_funding_clusters(wallet_funders)

    # Merge: union any overlapping clusters
    all_cluster_sets: List[set] = []
    for group in temporal_clusters + funding_clusters:
        s = set(group)
        merged = False
        for existing in all_cluster_sets:
            if existing & s:
                existing |= s
                merged = True
                break
        if not merged:
            all_cluster_sets.append(s)

    # Score each cluster
    scored_clusters = []
    for cluster_set in all_cluster_sets:
        wallets_in = list(cluster_set)
        scored = _score_cluster(
            wallets_in, wallet_times, wallet_funders,
            wallet_tx_counts, wallet_first_times, now_ts
        )
        # Compute supply held by this cluster
        supply_held = sum(
            next((h["pct"] for h in wallet_holders if h["address"] == w), 0.0)
            for w in wallets_in
        )
        scored["supply_pct"] = round(supply_held, 4)
        scored_clusters.append(scored)

    scored_clusters.sort(key=lambda c: c["bri"], reverse=True)

    # Aggregate stats
    risky_wallets = set()
    for c in scored_clusters:
        if c["tier"] in ("HIGH", "VERY_HIGH"):
            risky_wallets.update(c["wallets"])

    risky_supply_pct = round(
        sum(h["pct"] for h in wallet_holders if h["address"] in risky_wallets), 4
    )

    high_clusters = sum(1 for c in scored_clusters if c["tier"] in ("HIGH", "VERY_HIGH"))
    avg_bri = round(
        sum(c["bri"] for c in scored_clusters) / len(scored_clusters), 1
    ) if scored_clusters else 0.0

    # Overall status banner
    if risky_supply_pct >= 15 and high_clusters >= 3:
        status = "COORDINATION_HIGH_IMPACT"
        status_label = "High coordination, significant supply impact"
    elif risky_supply_pct >= 5 or high_clusters >= 2:
        status = "COORDINATION_MEDIUM_IMPACT"
        status_label = "Coordination detected, moderate supply impact"
    elif scored_clusters:
        status = "COORDINATION_LOW_IMPACT"
        status_label = "Coordination detected, low supply impact"
    else:
        status = "UNCOORDINATED"
        status_label = "No significant coordination detected"

    return {
        "status": status,
        "status_label": status_label,
        "risky_supply_pct": risky_supply_pct,
        "total_clusters": len(scored_clusters),
        "high_clusters": high_clusters,
        "avg_bri": avg_bri,
        "clusters": scored_clusters,
        "wallets_analyzed": len(wallets),
    }


def _empty_report() -> Dict[str, Any]:
    return {
        "status": "INSUFFICIENT_DATA",
        "status_label": "Not enough wallet holders to analyze",
        "risky_supply_pct": 0.0,
        "total_clusters": 0,
        "high_clusters": 0,
        "avg_bri": 0.0,
        "clusters": [],
        "wallets_analyzed": 0,
    }
