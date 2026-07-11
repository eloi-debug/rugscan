"""Canonical multi-chain API router.

Exposes the chain-agnostic ``/scan`` route and mounts onto the existing
FastAPI app (see ``server.py``) via ``app.include_router``. The legacy
``/api/*`` Solana routes are untouched and keep working exactly as before;
this router only *adds* the new canonical entry point.

    GET /scan?chain=solana&token=<address>

  * ``chain`` defaults to ``solana`` when omitted (existing callers unaffected).
  * A fully-implemented chain runs its adapter's ``scan()``.
  * A known-but-stubbed chain (evm/tron/ton/hyperliquid) returns HTTP 501.
  * A completely unknown chain also returns HTTP 501, listing what's supported.
"""
from __future__ import annotations

import logging
import time
from typing import Any, Dict

from fastapi import APIRouter, HTTPException, Query

from adapters import get_adapter, known_chains, supported_chains
from adapters.solana import InvalidAddressError

log = logging.getLogger("rugscan.core.api")

router = APIRouter()


@router.get("/scan")
def scan(
    token: str = Query(..., min_length=1, description="Token / contract address"),
    chain: str = Query("solana", description="Chain key (default: solana)"),
) -> Dict[str, Any]:
    chain_key = (chain or "solana").lower().strip()

    try:
        adapter = get_adapter(chain_key)
    except KeyError:
        raise HTTPException(
            status_code=501,
            detail={
                "error": "unknown_chain",
                "chain": chain_key,
                "message": f"Chain '{chain_key}' is not recognized.",
                "supported": supported_chains(),
                "known": known_chains(),
            },
        )

    if not adapter.IMPLEMENTED:
        raise HTTPException(
            status_code=501,
            detail={
                "error": "chain_not_yet_supported",
                "chain": chain_key,
                "message": (
                    f"{adapter.display_name} scanning is not implemented yet "
                    f"(Phase 1 stub). Supported chains: "
                    f"{', '.join(supported_chains())}."
                ),
                "supported": supported_chains(),
            },
        )

    log.info("scan request chain=%s token=%s", chain_key, token)
    t0 = time.time()
    try:
        report = adapter.scan(token)
    except InvalidAddressError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except NotImplementedError as exc:
        raise HTTPException(status_code=501, detail=str(exc))
    except Exception as exc:
        log.exception("scan failed chain=%s token=%s: %s", chain_key, token, exc)
        raise HTTPException(status_code=500, detail=f"Scan failed: {exc}")

    report.setdefault("chain", chain_key)
    report["elapsed_ms"] = int((time.time() - t0) * 1000)
    return report


@router.get("/chains")
def chains() -> Dict[str, Any]:
    """List registered chains and which are fully supported."""
    return {"supported": supported_chains(), "known": known_chains()}
