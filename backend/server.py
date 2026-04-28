"""FastAPI backend for the Solana Token Risk Scanner.

Endpoints:
  GET  /api/health
  POST /api/scan { mint_address: str } -> full risk report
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

logging.basicConfig(level=logging.INFO,
                    format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("rugscan")

app = FastAPI(title="Solana Token Risk Scanner API", version="1.0.0")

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
_cache: Dict[str, tuple[float, Dict[str, Any]]] = {}

_BASE58_RE = re.compile(r"^[1-9A-HJ-NP-Za-km-z]{32,44}$")


class ScanRequest(BaseModel):
    mint_address: str = Field(..., min_length=32, max_length=64)


def _validate_mint(mint: str) -> str:
    mint = mint.strip()
    if not _BASE58_RE.match(mint):
        raise HTTPException(status_code=400,
                            detail="Invalid Solana mint address format.")
    return mint


def _cache_get(key: str) -> Optional[Dict[str, Any]]:
    item = _cache.get(key)
    if not item:
        return None
    ts, value = item
    if time.time() - ts > CACHE_TTL:
        _cache.pop(key, None)
        return None
    return value


def _cache_set(key: str, value: Dict[str, Any]) -> None:
    _cache[key] = (time.time(), value)


@app.get("/api/health")
def health() -> Dict[str, Any]:
    return {
        "status": "ok",
        "service": "rugscan",
        "rpc_configured": bool(os.environ.get("SOLANA_RPC_URL")),
        "cache_size": len(_cache),
    }


@app.post("/api/scan")
def scan(req: ScanRequest) -> Dict[str, Any]:
    mint = _validate_mint(req.mint_address)
    cached = _cache_get(mint)
    if cached:
        out = dict(cached)
        out["cached"] = True
        return out
    log.info("scan request mint=%s", mint)
    t0 = time.time()
    try:
        report = scan_mint(mint)
    except Exception as exc:  # noqa: BLE001
        log.exception("scan_mint failed for %s: %s", mint, exc)
        raise HTTPException(status_code=500, detail=f"Scan failed: {exc}")
    report["elapsed_ms"] = int((time.time() - t0) * 1000)
    report["cached"] = False
    _cache_set(mint, report)
    return report


@app.get("/api/scan/{mint}")
def scan_get(mint: str) -> Dict[str, Any]:
    """Convenience GET wrapper for share-link auto-scan."""
    return scan(ScanRequest(mint_address=mint))


if __name__ == "__main__":
    uvicorn.run(app, host="127.0.0.1", port=8000)
