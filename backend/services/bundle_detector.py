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
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Callable, Dict, List, Optional, Tuple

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
DEFAULT_WALLET_CAP = 50          # standalone fast-path cap (looser budget)
MAX_WALLET_WORKERS = int(os.environ.get("BUNDLE_MAX_WORKERS", "5"))  # bounded concurrency (free-tier)

# A "caller" is just (method, params) -> result. The scanner injects its
# shared failover+cached SharedRpc.call; absent that we fall back to the local
# single-endpoint client below.
Caller = Callable[[str, list], Any]


# ---------------------------------------------------------------------------
# RPC helpers (fallback single-endpoint client; the scanner injects a shared
# failover client + per-scan cache via the `rpc` parameter instead).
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
#
# Every enrichment call goes through a `Caller` — (method, params) -> result —
# so the scanner can inject its shared failover+cached RPC, while standalone
# use still works against the local single-endpoint client. `_enrich_wallet`
# does ONE oldest-signature walk per wallet and derives first-tx time, tx
# count, AND funder from it, instead of paging the wallet's history three
# separate times (the old hot-path cost ~3 walks × N wallets).
# ---------------------------------------------------------------------------

def _enrich_wallet(call: Caller, wallet: str) -> Dict[str, Any]:
    """Single-pass enrichment for one wallet.

    Walks the wallet's signature history exactly once to find the oldest tx,
    then fetches that one transaction to identify the funder. Returns:
        {first_tx_time, tx_count, funder}
    All fields degrade to None/0 on any RPC failure — bundle analysis must
    never crash a scan.
    """
    out: Dict[str, Any] = {"first_tx_time": None, "tx_count": 0, "funder": None}

    # Single walk to the oldest page. The first page's length doubles as the
    # (capped) tx-count approximation.
    before: Optional[str] = None
    oldest_sig: Optional[str] = None
    oldest_time: Optional[int] = None
    first_page_len = 0
    for page in range(6):
        params: List[Any] = [wallet, {"limit": 1000}]
        if before:
            params[1]["before"] = before
        try:
            sigs = call("getSignaturesForAddress", params) or []
        except Exception:
            break
        if not sigs:
            break
        if page == 0:
            first_page_len = len(sigs)
        last = sigs[-1]
        oldest_sig = last.get("signature")
        oldest_time = last.get("blockTime")
        if len(sigs) < 1000:
            break
        before = oldest_sig
    out["first_tx_time"] = oldest_time
    out["tx_count"] = first_page_len

    if not oldest_sig:
        return out

    try:
        tx = call("getTransaction",
                  [oldest_sig, {"encoding": "jsonParsed",
                                "maxSupportedTransactionVersion": 0}])
    except Exception as e:
        log.debug("funder tx fetch failed for %s: %s", wallet, e)
        return out
    if not tx:
        return out
    keys = (tx.get("transaction", {}).get("message", {})
            .get("accountKeys", []) or [])
    for k in keys:
        if isinstance(k, dict):
            if k.get("signer") and k.get("pubkey") != wallet:
                out["funder"] = k["pubkey"]
                break
        elif k != wallet:
            out["funder"] = k
            break
    return out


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
    rpc: Optional[Any] = None,
    wallet_cap: int = DEFAULT_WALLET_CAP,
) -> Dict[str, Any]:
    """
    Given a list of holder dicts (address, amount, pct, label, owner),
    return a BRI report matching trench.bot's output structure.

    `rpc` is the scanner's SharedRpc (failover client + per-scan cache). When
    supplied, every wallet enrichment call reuses it; otherwise we open a local
    single-endpoint client. `wallet_cap` bounds how many top wallet holders we
    enrich (the inline scan path passes a tighter cap than the standalone fast
    path) — wallet enrichment is the dominant cost, so the cap is the main
    latency lever.
    """
    # Only analyze real wallet holders (skip LP, burn addresses)
    wallet_holders = [
        h for h in holders
        if h.get("label") == "wallet" and h.get("address")
    ]
    # Cap at the top `wallet_cap` wallets — they carry the coordination signal.
    wallet_holders = wallet_holders[:max(0, wallet_cap)]
    wallets = [h["address"] for h in wallet_holders]

    if len(wallets) < 2:
        return _empty_report()

    now_ts = int(time.time())

    wallet_times: Dict[str, Optional[int]] = {}
    wallet_funders: Dict[str, Optional[str]] = {}
    wallet_tx_counts: Dict[str, int] = {}
    wallet_first_times: Dict[str, Optional[int]] = {}

    # Resolve the Caller. With a shared rpc we reuse its failover client +
    # cache; without one we open a local single-endpoint client just for this
    # call and bind it into the caller closure.
    local_client: Optional[httpx.Client] = None
    if rpc is not None:
        call: Caller = rpc.call
    else:
        local_client = httpx.Client()
        def call(method: str, params: list) -> Any:  # noqa: E306
            return _rpc(local_client, method, params)

    try:
        # Bounded concurrency: enrich wallets in parallel but cap workers so we
        # stay friendly to free-tier RPC rate limits. The shared httpx.Client
        # is safe for concurrent requests, and the per-scan cache de-dupes any
        # repeated (method, params) across threads.
        def _do(w: str) -> Tuple[str, Dict[str, Any]]:
            try:
                return w, _enrich_wallet(call, w)
            except Exception:
                return w, {"first_tx_time": None, "tx_count": 0, "funder": None}

        with ThreadPoolExecutor(max_workers=max(1, MAX_WALLET_WORKERS)) as pool:
            for w, info in pool.map(_do, wallets):
                wallet_first_times[w] = info.get("first_tx_time")
                wallet_times[w] = info.get("first_tx_time")
                wallet_funders[w] = info.get("funder")
                wallet_tx_counts[w] = info.get("tx_count") or 0
    finally:
        if local_client is not None:
            local_client.close()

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
