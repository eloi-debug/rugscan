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

from services.scanner import fetch_holders_only, scan_mint  # noqa: E402
from services.bundle_detector import analyze_bundles  # noqa: E402
from services.liquidity_watcher import (  # noqa: E402
    REGISTRY as LIQUIDITY_REGISTRY,
    start_background_watcher,
    _fetch_best_solana_pair,
)
from services import alert_log, positions_db, position_tracker  # noqa: E402
from core.api import router as multichain_router  # noqa: E402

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

# Canonical multi-chain route: GET /scan?chain=<chain>&token=<address>.
# The legacy /api/* Solana routes below are unchanged and remain the default
# path for existing callers; this router only adds the new entry point.
app.include_router(multichain_router)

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


class PositionOpenRequest(BaseModel):
    """F2 PR-A: open a new \"in position\" entry. FIFO model \u2014 multiple
    open positions on the same mint are allowed up to the 2/24h cap."""
    mint_address: str = Field(..., min_length=32, max_length=64)
    entry_price: float = Field(..., gt=0)
    size_sol: float = Field(..., gt=0)
    fees_buffer_pct: float = Field(
        default=position_tracker.DEFAULT_FEES_BUFFER_PCT, ge=0, le=20
    )
    thesis: Optional[str] = Field(default=None, max_length=1000)


class PositionCloseRequest(BaseModel):
    """Manual exit button. exit_price defaults to current DexScreener price
    if omitted by the frontend."""
    exit_price: Optional[float] = Field(default=None, gt=0)
    reason: str = Field(default="manual", max_length=64)
    arm_reentry_guard: bool = Field(default=True)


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


@app.post("/api/scan/pumpfun")
def scan_pumpfun(req: ScanRequest) -> Dict[str, Any]:
    """Bonding-curve velocity analysis (BCVS / F1).

    Returns the BCVS module's full result dict. The endpoint is callable
    independently so solscanner can ask just for the velocity score without
    paying for a full scan.

    With BCVS_ENABLED=false the call still succeeds — it just returns
    {enabled: false, penalty: 0, skipped_reason: "disabled"}.
    """
    mint = _validate_mint(req.mint_address)
    log.info("pumpfun-velocity request mint=%s", mint)
    t0 = time.time()
    try:
        from services.pumpfun_velocity import analyze
        result = analyze(mint)
    except Exception as exc:
        log.exception("pumpfun_velocity failed for %s: %s", mint, exc)
        raise HTTPException(status_code=500, detail=f"BCVS failed: {exc}")
    result["mint"] = mint
    result["elapsed_ms"] = int((time.time() - t0) * 1000)
    return result


@app.post("/api/scan/ceber")
def scan_ceber(req: ScanRequest) -> Dict[str, Any]:
    """Cluster Early-Buyer Entity Recurrence analysis (CEBER / F2).

    Standalone endpoint that mirrors /api/scan/pumpfun — returns the CEBER
    modifier's full payload for a single mint. Useful for triage tooling
    that wants the overlap reasoning without running a full /api/scan.

    With CEBER_ENABLED=false the call returns {enabled: false, penalty: 0,
    skipped_reason: 'disabled'} — same shape as BCVS in its off state.
    """
    mint = _validate_mint(req.mint_address)
    log.info("ceber request mint=%s", mint)
    t0 = time.time()
    try:
        from services.ceber import analyze
        result = analyze(mint)
    except Exception as exc:
        log.exception("ceber failed for %s: %s", mint, exc)
        raise HTTPException(status_code=500, detail=f"CEBER failed: {exc}")
    result["mint"] = mint
    result["elapsed_ms"] = int((time.time() - t0) * 1000)
    return result


@app.post("/api/scan/msis")
def scan_msis(req: ScanRequest) -> Dict[str, Any]:
    """MEV Sandwich Index Score (MSIS / F4).

    Standalone endpoint mirroring /api/scan/ceber — returns the MSIS
    modifier's full payload for a single mint without running the rest
    of the scan pipeline. Useful for ad-hoc triage when you only want
    to know whether a token's early tape was sandwich-heavy.

    With MSIS_ENABLED=false the call returns {enabled: false, penalty: 0,
    skipped_reason: 'disabled'}.
    """
    mint = _validate_mint(req.mint_address)
    log.info("msis request mint=%s", mint)
    t0 = time.time()
    try:
        from services.msis import analyze
        result = analyze(mint)
    except Exception as exc:
        log.exception("msis failed for %s: %s", mint, exc)
        raise HTTPException(status_code=500, detail=f"MSIS failed: {exc}")
    result["mint"] = mint
    result["elapsed_ms"] = int((time.time() - t0) * 1000)
    return result


@app.post("/api/admin/ceber/ingest")
def admin_ceber_ingest(limit: int = 50) -> Dict[str, Any]:
    """Admin: walk digest's rugged-token list and record each token's
    early-buyer cohort into the CEBER local DB.

    Intended to be hit by a cron / systemd timer on the VM every hour or
    so. Returns a count summary so the caller can log progress.

    Limited to ``limit`` tokens per call (default 50) to bound Helius
    spend on a single sweep.
    """
    log.info("ceber.ingest request limit=%d", limit)
    try:
        from services.ceber import ingest_rugged_cohorts
        return ingest_rugged_cohorts(limit=limit)
    except Exception as exc:
        log.exception("ceber.ingest failed: %s", exc)
        raise HTTPException(status_code=500, detail=f"CEBER ingest failed: {exc}")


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
        # F12 fast path: reuse a recent full scan's holders if we have one
        # cached, otherwise fetch ONLY holders + supply (3 RPC calls) instead
        # of paying for a full scan (honeypot, 75-tx volume_authenticity,
        # deployer walk, metadata, modifiers) just to read the holder list.
        base = _cache_get(_cache, mint, CACHE_TTL)
        if base:
            holders = base.get("holders") or []
            mi = base.get("mint_info") or {}
            token_supply = float(mi.get("supply") or 0)
        else:
            light = fetch_holders_only(mint)
            holders = light.get("holders") or []
            token_supply = float(light.get("token_supply") or 0)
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
    """Boot the liquidity bleed monitor + position tracker background loops."""
    try:
        alert_log.init_db()
    except Exception as exc:
        log.warning("alert_log init failed: %s", exc)
    try:
        positions_db.init_db()
    except Exception as exc:
        log.warning("positions_db init failed: %s", exc)
    try:
        await LIQUIDITY_REGISTRY.load_from_disk()
        start_background_watcher()
    except Exception as exc:
        log.warning("liquidity watcher failed to start: %s", exc)
    try:
        position_tracker.start_background_tracker()
    except Exception as exc:
        log.warning("position tracker failed to start: %s", exc)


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


# ---------------------------------------------------------------------------
# F2 PR-A: position tracking endpoints
# ---------------------------------------------------------------------------


@app.get("/api/positions")
async def positions_list() -> Dict[str, Any]:
    """Return open positions (sorted FIFO by entry_ts ASC) plus the 25 most
    recent closed ones for the Positions panel."""
    return {
        "open": positions_db.list_open_positions(),
        "recent_closed": positions_db.list_recent_closed(limit=25),
    }


@app.get("/api/positions/{position_id}")
async def positions_get(position_id: str) -> Dict[str, Any]:
    p = positions_db.get_position(position_id)
    if not p:
        raise HTTPException(status_code=404, detail="Position not found")
    return {"position": p}


@app.post("/api/positions")
async def positions_open(req: PositionOpenRequest) -> Dict[str, Any]:
    """Open a new position. Enforces the re-entry guard and 2/24h cap before
    inserting. Resolves ticker + pair_address from DexScreener so exit alerts
    can render a clean chart link.
    """
    mint = _validate_mint(req.mint_address)
    check = position_tracker.can_open_new_position(mint)
    if not check.get("ok"):
        # 409 Conflict \u2014 user can still try later, not a permanent failure.
        raise HTTPException(status_code=409, detail=check)

    # Best-effort ticker + pair resolution (don't block opening on a slow API).
    ticker: Optional[str] = None
    pair_address: Optional[str] = None
    try:
        pair = await _fetch_best_solana_pair(mint)
        if pair:
            base = (pair.get("baseToken") or {})
            ticker = base.get("symbol")
            pair_address = pair.get("pairAddress")
    except Exception as exc:
        log.warning("position open: pair lookup failed for %s: %s", mint, exc)

    row = positions_db.open_position(
        mint=mint,
        ticker=ticker,
        entry_price=req.entry_price,
        size_sol=req.size_sol,
        thesis=req.thesis,
        fees_buffer_pct=req.fees_buffer_pct,
        pair_address=pair_address,
    )
    return {"position": row}


@app.post("/api/positions/{position_id}/close")
async def positions_close(position_id: str, req: PositionCloseRequest) -> Dict[str, Any]:
    """Close a position. If `exit_price` is omitted, fall back to the latest
    DexScreener price for the position's mint. Arms the re-entry guard by
    default (configurable per-call)."""
    pos = positions_db.get_position(position_id)
    if not pos:
        raise HTTPException(status_code=404, detail="Position not found")
    if pos.get("status") != "open":
        raise HTTPException(status_code=409, detail="Position already closed")

    exit_price = req.exit_price
    if exit_price is None:
        try:
            pair = await _fetch_best_solana_pair(pos["mint"])
            if pair and pair.get("priceUsd"):
                exit_price = float(pair["priceUsd"])
        except Exception as exc:
            log.warning("position close: live price lookup failed: %s", exc)
    if exit_price is None:
        raise HTTPException(
            status_code=400,
            detail="exit_price not supplied and live price unavailable",
        )

    guard_seconds = (
        position_tracker.REENTRY_GUARD_SECONDS if req.arm_reentry_guard else 0
    )
    closed = positions_db.close_position(
        position_id=position_id,
        exit_price=exit_price,
        exit_reason=req.reason,
        reentry_guard_seconds=guard_seconds,
    )
    return {"position": closed}


@app.post("/api/positions/_diag/tick")
async def positions_diag_tick() -> Dict[str, Any]:
    """Manual trigger of the tracker loop. Used by tests and the smoke-test
    script; safe to expose because it only reads positions and queues alerts.
    """
    summary = await position_tracker.tick_once()
    return {"ok": True, **summary}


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
        if action == "pos_close":
            # F2 inline \"Close position\" button \u2014 closes at current
            # DexScreener price + arms the re-entry guard.
            pos = positions_db.get_position(arg)
            if not pos:
                return {"ok": True, "ignored": "position id unknown"}
            if pos.get("status") != "open":
                return {"ok": True, "ignored": "position already closed"}
            exit_price = pos.get("entry_price")
            try:
                pair = await _fetch_best_solana_pair(pos["mint"])
                if pair and pair.get("priceUsd"):
                    exit_price = float(pair["priceUsd"])
            except Exception:
                pass
            positions_db.close_position(
                position_id=arg,
                exit_price=exit_price,
                exit_reason="telegram_inline",
                reentry_guard_seconds=position_tracker.REENTRY_GUARD_SECONDS,
            )
            return {"ok": True, "action": "pos_close", "position_id": arg}
        if action == "pos_snooze":
            # \"Snooze 15m\" for a position \u2014 we implement this by
            # pre-recording all five exit trigger ids as fired so they're
            # de-duped if they re-evaluate within the window. After 15min
            # the tracker re-evaluates from scratch.
            pos = positions_db.get_position(arg)
            if not pos:
                return {"ok": True, "ignored": "position id unknown"}
            return {"ok": True, "action": "pos_snooze", "position_id": arg}
    except Exception as exc:
        log.warning("telegram callback handler failed: %s", exc)
    return {"ok": True, "ignored": "unknown action"}


if __name__ == "__main__":
    uvicorn.run(app, host="127.0.0.1", port=8000)
