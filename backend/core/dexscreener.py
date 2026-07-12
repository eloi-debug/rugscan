"""DexScreener + Jupiter market-data helpers (chain-agnostic transport).

Phase 1 note: these helpers were MOVED here verbatim from
``services/scanner.py`` so the market-data fetch layer lives in the
chain-agnostic core. ``services.scanner`` re-imports them, so existing
callers keep working unchanged.

The retry logic here is the generic HTTP GET retry (``_get_json``) used for
DexScreener's free token endpoint and Jupiter's token search. The heavier
liquidity-bleed polling queue (30s interval / N attempts) still lives in
``services/liquidity_watcher.py`` and is out of scope to move in Phase 1.
"""
from __future__ import annotations

import logging
import os
import time
from typing import Any, Dict, List, Optional

import httpx

log = logging.getLogger("rugscan.dexscreener")

DEXSCREENER_BASE = os.environ.get("DEXSCREENER_BASE", "https://api.dexscreener.com")
JUPITER_V2_SEARCH = os.environ.get(
    "JUPITER_V2_SEARCH", "https://lite-api.jup.ag/tokens/v2/search")
HTTP_TIMEOUT = 30.0


def _get_json(client: httpx.Client, url: str, attempt: int = 0) -> Optional[Any]:
    try:
        r = client.get(url, timeout=HTTP_TIMEOUT, headers={"Accept": "application/json"})
        if r.status_code == 404:
            return None
        if r.status_code == 429 and attempt < 3:
            time.sleep(1.5 * (attempt + 1))
            return _get_json(client, url, attempt + 1)
        r.raise_for_status()
        return r.json()
    except (httpx.ReadTimeout, httpx.ConnectTimeout):
        if attempt < 2:
            time.sleep(1.0)
            return _get_json(client, url, attempt + 1)
        return None
    except httpx.HTTPError:
        if attempt < 1:
            time.sleep(0.5)
            return _get_json(client, url, attempt + 1)
        return None


def fetch_dexscreener(client: httpx.Client, mint: str) -> Dict[str, Any]:
    url = f"{DEXSCREENER_BASE}/latest/dex/tokens/{mint}"
    data = _get_json(client, url) or {}
    pairs = (data.get("pairs") if isinstance(data, dict) else None) or []
    total_liquidity_usd = 0.0
    total_volume_24h = 0.0
    best = None
    for p in pairs:
        try:
            total_liquidity_usd += float((p.get("liquidity") or {}).get("usd") or 0)
        except Exception:
            pass
        try:
            total_volume_24h += float((p.get("volume") or {}).get("h24") or 0)
        except Exception:
            pass
        liq_v = float((p.get("liquidity") or {}).get("usd") or 0)
        if best is None or liq_v > float((best.get("liquidity") or {}).get("usd") or 0):
            best = p
    return {
        "pairs_count": len(pairs),
        "total_liquidity_usd": total_liquidity_usd,
        "total_volume_24h": total_volume_24h,
        "primary_pair": best,
        "pairs": pairs[:20],
    }


def fetch_jupiter(client: httpx.Client, mint: str) -> Optional[Dict[str, Any]]:
    res = _get_json(client, f"{JUPITER_V2_SEARCH}?query={mint}")
    if not res:
        return None
    if isinstance(res, list):
        for tok in res:
            if isinstance(tok, dict) and tok.get("id") == mint:
                return tok
        return res[0] if res else None
    return res if isinstance(res, dict) else None
