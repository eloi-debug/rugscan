"""FastAPI backend for the Solana Token Risk Scanner.

Endpoints:
  GET    /api/health
  POST   /api/scan { mint_address: str }              -> full risk report
  POST   /api/scan/bundles { mint_address: str }      -> scan + BRI bundle analysis
  GET    /api/bundles/{mint}                          -> BRI-only report (fast path)
  GET    /api/watchlist                               -> liquidity bleed monitor list
  POST   /api/watchlist { mint_address, track_fib? }  -> add a mint to the watchlist
  PATCH  /api/watchlist/{mint} { track_fib }          -> toggle Fib entry tracking
  DELETE /api/watchlist/{mint}                        -> remove a mint from the watchlist
  POST   /api/alerts/snooze { mint, hours }           -> snooze all alerts for a mint
  POST   /api/alerts/mute { mint, muted }             -> mute/unmute a mint's alerts
  GET    /api/alerts/log?limit=&mint=                 -> recent Telegram alerts journal
  POST   /api/telegram/callback                       -> Telegram inline-button webhook
"""
from __future__ import annotations

import logging
import os
import re
import time
from typing import Any, Dict, Optional

import uvicorn
from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field

load_dotenv()  # load /app/backend/.env

from services.scanner import scan_mint  # noqa: E402
from services.bundle_detector import analyze_bundles  # noqa: E402
from services.liquidity_watcher import (  # noqa: E402
    REGISTRY as LIQUIDITY_REGISTRY,
    start_background_watcher,
)
from services import alert_log  # noqa: E402

logging.basicConfig(level=logging.INFO,
                    format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("rugscan")

app = FastAPI(title="Solana Token Risk Scanner API", version="2.0.0")

origins_env = os.environ.get("CORS_ORIGINS", "*")
allow_origins = ["*"] if origins_env.strip() == "*" else [
    o.strip() for o in origins_env.split(",") if o.strip()
]
app.add_middleware(
    CORSMiddleware,
    allow_origins=allow_origins,
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)

CACHE_TTL = int(os.environ.get("CACHE_TTL_SECONDS", "60"))
BUNDLE_CACHE_TTL = int(os.environ.get("BUNDLE_CACHE_TTL_SECONDS", "120"))
_cache: Dict[str, tuple[float, Dict[str, Any]]] = {}
_bundle_cache: Dict[str, tuple[float, Dict[str, Any]]] = {}

_BASE58_RE = re.compile(r"^[1-9A-HJ-NP-Za-km-z]{32,44}$")


class ScanRequest(BaseModel):
    mint_address: str = Field(..., min_length=32, max_length=64)


class WatchlistAddRequest(BaseModel):
    mint_address: str = Field(..., min_length=32, max_length=64)
    # Opt-in Fibonacci entry-signal tracking. Defaults to False to keep the
    # watcher loop cheap and signal noise low.
    track_fib: bool = Field(default=False)


class WatchlistPatchRequest(BaseModel):
    track_fib: bool


class SnoozeRequest(BaseModel):
    mint: str = Field(..., min_length=32, max_length=64)
    hours: float = Field(..., ge=0.0, le=720.0)  # 0 clears, up to 30 days


class MuteRequest(BaseModel):
    mint: str = Field(..., min_length=32, max_length=64)
    muted: bool


def _validate_mint(mint: str) -> str:
    mint = mint.strip()
    if not _BASE58_RE.match(mint):
        raise HTTPException(status_code=400,
                            detail="Invalid Solana mint address format.")
    return mint


def _cache_get(store: Dict, key: str, ttl: int) -> Optional[Dict[str, Any]]:
    item = store.get(key)
    if not item:
        return None
    ts, value = item
    if time.time() - ts > ttl:
        store.pop(key, None)
        return None
    return value


def _cache_set(store: Dict, key: str, value: Dict[str, Any]) -> None:
    store[key] = (time.time(), value)


@app.get("/api/health")
def health() -> Dict[str, Any]:
    return {
        "status": "ok",
        "service": "rugscan",
        "version": "2.0.0",
        "rpc_configured": bool(os.environ.get("SOLANA_RPC_URL")),
        "helius_configured": bool(os.environ.get("HELIUS_API_KEY")),
        "cache_size": len(_cache),
        "bundle_cache_size": len(_bundle_cache),
    }


@app.post("/api/scan")
def scan(req: ScanRequest) -> Dict[str, Any]:
    """Standard scan — no bundle analysis (fast)."""
    mint = _validate_mint(req.mint_address)
    cached = _cache_get(_cache, mint, CACHE_TTL)
    if cached:
        out = dict(cached)
        out["cached"] = True
        return out
    log.info("scan request mint=%s", mint)
    t0 = time.time()
    try:
        report = scan_mint(mint, include_bundles=False)
    except Exception as exc:
        log.exception("scan_mint failed for %s: %s", mint, exc)
        raise HTTPException(status_code=500, detail=f"Scan failed: {exc}")
    report["elapsed_ms"] = int((time.time() - t0) * 1000)
    report["cached"] = False
    _cache_set(_cache, mint, report)
    return report


@app.get("/api/scan/{mint}")
def scan_get(mint: str) -> Dict[str, Any]:
    """Convenience GET wrapper for share-link auto-scan (no bundles)."""
    return scan(ScanRequest(mint_address=mint))


@app.post("/api/scan/bundles")
def scan_with_bundles(req: ScanRequest) -> Dict[str, Any]:
    """Full scan including BRI bundle/cluster analysis (slower ~10-30s)."""
    mint = _validate_mint(req.mint_address)
    cache_key = f"full:{mint}"
    cached = _cache_get(_cache, cache_key, BUNDLE_CACHE_TTL)
    if cached:
        out = dict(cached)
        out["cached"] = True
        return out
    log.info("scan+bundles request mint=%s", mint)
    t0 = time.time()
    try:
        report = scan_mint(mint, include_bundles=True)
    except Exception as exc:
        log.exception("scan_mint(bundles) failed for %s: %s", mint, exc)
        raise HTTPException(status_code=500, detail=f"Scan failed: {exc}")
    report["elapsed_ms"] = int((time.time() - t0) * 1000)
    report["cached"] = False
    _cache_set(_cache, cache_key, report)
    return report


@app.get("/api/bundles/{mint}")
def bundles_only(mint: str) -> Dict[str, Any]:
    """
    Fast-path BRI-only endpoint.
    Runs a standard scan to get holders, then runs bundle analysis.
    Response mirrors trench.bot's cluster output structure.
    """
    mint = _validate_mint(mint)
    cached = _cache_get(_bundle_cache, mint, BUNDLE_CACHE_TTL)
    if cached:
        out = dict(cached)
        out["cached"] = True
        return out
    log.info("bundles-only request mint=%s", mint)
    t0 = time.time()
    try:
        # Get holders via standard scan (cached if recent)
        base = _cache_get(_cache, mint, CACHE_TTL)
        if not base:
            base = scan_mint(mint, include_bundles=False)
            _cache_set(_cache, mint, base)
        holders = base.get("holders") or []
        mi = base.get("mint_info") or {}
        token_supply = float(mi.get("supply") or 0)
        bri_report = analyze_bundles(holders, token_supply)
    except Exception as exc:
        log.exception("bundles_only failed for %s: %s", mint, exc)
        raise HTTPException(status_code=500, detail=f"Bundle analysis failed: {exc}")
    out = {
        "mint": mint,
        "elapsed_ms": int((time.time() - t0) * 1000),
        "cached": False,
        **bri_report,
    }
    _cache_set(_bundle_cache, mint, out)
    return out


@app.on_event("startup")
async def _startup_liquidity_watcher() -> None:
    """Boot the liquidity bleed monitor background loop on app startup."""
    try:
        alert_log.init_db()
    except Exception as exc:
        log.warning("alert_log init failed: %s", exc)
    try:
        await LIQUIDITY_REGISTRY.load_from_disk()
        start_background_watcher()
    except Exception as exc:
        log.warning("liquidity watcher failed to start: %s", exc)


@app.get("/api/watchlist")
async def watchlist_list() -> Dict[str, Any]:
    """List all tokens currently being watched, with tier + deltas + history.

    The frontend polls this every ~15s to render the Liquidity Bleed dashboard
    and to detect tier transitions for browser notifications.
    """
    items = await LIQUIDITY_REGISTRY.list()
    return {"tokens": items, "count": len(items)}


@app.post("/api/watchlist")
async def watchlist_add(req: WatchlistAddRequest) -> Dict[str, Any]:
    """Add a mint to the watchlist. Resolves the deepest Solana pair from
    DexScreener and uses its current liquidity as the baseline. If
    `track_fib` is true, also runs the Fibonacci entry-signal module on
    every poll for this token.
    """
    mint = _validate_mint(req.mint_address)
    try:
        token = await LIQUIDITY_REGISTRY.add(mint, track_fib=req.track_fib)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    except Exception as exc:
        log.exception("watchlist add failed for %s: %s", mint, exc)
        raise HTTPException(status_code=500, detail=f"Failed to add: {exc}")
    return {"token": token}


@app.patch("/api/watchlist/{mint}")
async def watchlist_patch(mint: str, req: WatchlistPatchRequest) -> Dict[str, Any]:
    """Toggle Fibonacci entry-signal tracking on an existing watched token."""
    mint = _validate_mint(mint)
    token = await LIQUIDITY_REGISTRY.set_track_fib(mint, req.track_fib)
    if token is None:
        raise HTTPException(status_code=404, detail="Mint not on watchlist.")
    return {"token": token}


@app.delete("/api/watchlist/{mint}")
async def watchlist_remove(mint: str) -> Dict[str, Any]:
    """Stop watching a mint."""
    mint = _validate_mint(mint)
    removed = await LIQUIDITY_REGISTRY.remove(mint)
    if not removed:
        raise HTTPException(status_code=404, detail="Mint not on watchlist.")
    return {"ok": True, "mint": mint}


# ---------------------------------------------------------------------------
# Alerts: snooze, mute, journal log, Telegram inline-button webhook
# ---------------------------------------------------------------------------


@app.post("/api/alerts/snooze")
async def alerts_snooze(req: SnoozeRequest) -> Dict[str, Any]:
    """Snooze all Telegram alerts for a mint for N hours. hours=0 clears."""
    mint = _validate_mint(req.mint)
    token = await LIQUIDITY_REGISTRY.set_snooze(mint, req.hours)
    if token is None:
        raise HTTPException(status_code=404, detail="Mint not on watchlist.")
    return {"token": token}


@app.post("/api/alerts/mute")
async def alerts_mute(req: MuteRequest) -> Dict[str, Any]:
    """Mute/unmute all Telegram alerts for a mint indefinitely."""
    mint = _validate_mint(req.mint)
    token = await LIQUIDITY_REGISTRY.set_muted(mint, req.muted)
    if token is None:
        raise HTTPException(status_code=404, detail="Mint not on watchlist.")
    return {"token": token}


@app.get("/api/alerts/log")
async def alerts_log_recent(
    limit: int = 50, mint: Optional[str] = None
) -> Dict[str, Any]:
    """Return the most recent alerts for the AlertLogDrawer journal view."""
    if mint:
        mint = _validate_mint(mint)
    limit = max(1, min(int(limit), 500))
    rows = alert_log.recent(limit=limit, mint=mint)
    return {"alerts": rows, "count": len(rows)}


@app.post("/api/telegram/callback")
async def telegram_callback(update: Dict[str, Any]) -> Dict[str, Any]:
    """Webhook target for Telegram inline-button callbacks.

    Configure once via:
      curl -X POST "https://api.telegram.org/bot$TOKEN/setWebhook" \
        -d "url=https://<host>/api/telegram/callback"

    Supported callback_data formats:
      snooze_1h:<alert_id>   -> snooze that mint for 1 hour
      mute:<mint>            -> mute that mint indefinitely
    """
    cq = update.get("callback_query") or {}
    data = (cq.get("data") or "").strip()
    if not data or ":" not in data:
        return {"ok": True, "ignored": "no callback_data"}
    action, _, arg = data.partition(":")
    try:
        if action == "snooze_1h":
            row = alert_log.get(arg)
            if not row:
                return {"ok": True, "ignored": "alert id unknown"}
            await LIQUIDITY_REGISTRY.set_snooze(row["mint"], 1.0)
            return {"ok": True, "action": "snooze_1h", "mint": row["mint"]}
        if action == "mute":
            mint = _validate_mint(arg)
            await LIQUIDITY_REGISTRY.set_muted(mint, True)
            return {"ok": True, "action": "mute", "mint": mint}
    except Exception as exc:
        log.warning("telegram callback handler failed: %s", exc)
    return {"ok": True, "ignored": "unknown action"}


if __name__ == "__main__":
    uvicorn.run(app, host="127.0.0.1", port=8000)
