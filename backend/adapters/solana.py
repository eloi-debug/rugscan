"""Solana chain adapter.

Phase 1: this adapter is the real, working implementation. Rather than
duplicating the battle-tested scanner logic, it delegates to the existing
``services.scanner`` functions so Solana behavior is *byte-identical* to the
pre-refactor scanner:

  * ``scan()`` calls :func:`services.scanner.scan_mint`, which builds the
    normalized report and attaches ``core.scoring.compute_risk`` — the exact
    same code path the legacy ``/api/scan`` endpoint uses.
  * the eight granular interface methods (``token_meta`` … ``wash_trade``)
    are thin wrappers over the same scanner fetchers, normalized into the
    shapes described in ``adapters/base.py``. They exist so Phase 2 chains
    have a concrete reference and so callers can invoke a single check
    without a full scan.

Nothing in this file changes the score. The scoring rubric lives in
``core.scoring``; this adapter only supplies the normalized inputs.
"""
from __future__ import annotations

import re
from typing import Any, Dict, List

import httpx

from adapters.base import ChainAdapter, register
from services import scanner

_BASE58_RE = re.compile(r"^[1-9A-HJ-NP-Za-km-z]{32,44}$")


class InvalidAddressError(ValueError):
    """Raised when a token address is not a valid Solana mint."""


@register
class SolanaAdapter(ChainAdapter):
    chain = "solana"
    display_name = "Solana"
    IMPLEMENTED = True

    CONFIG: Dict[str, Any] = {
        "chain_id": "solana-mainnet-beta",
        "native_gas": "SOL",
        "type": "Solana L1 (SVM)",
        "token_program": "TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA",
        "metadata_program": scanner.TOKEN_METADATA_PROGRAM_ID,
        "explorer": "https://solscan.io",
        "market_data": "dexscreener+jupiter",
        "address_format": "base58 (32-44 chars)",
    }

    # -- validation ---------------------------------------------------------
    def validate_address(self, address: str) -> str:
        address = (address or "").strip()
        if not _BASE58_RE.match(address):
            raise InvalidAddressError("Invalid Solana mint address format.")
        return address

    # -- full scan (identical to legacy /api/scan path) ---------------------
    def scan(self, address: str, include_bundles: bool = False,
             **kwargs: Any) -> Dict[str, Any]:
        mint = self.validate_address(address)
        report = scanner.scan_mint(mint, include_bundles=include_bundles)
        report.setdefault("chain", self.chain)
        return report

    # -- granular normalized checks -----------------------------------------
    # These reuse the scanner's own fetchers so a standalone check returns the
    # same data the full scan would surface for that dimension.
    def token_meta(self, address: str) -> Dict[str, Any]:
        mint = self.validate_address(address)
        with httpx.Client() as client:
            info = scanner.fetch_mint_info(client, mint)
            md = scanner.fetch_metadata(client, mint)
        return {
            "name": md.get("name"),
            "symbol": md.get("symbol"),
            "decimals": info.get("decimals"),
            "supply": info.get("supply"),
            "total_holders": None,  # not available from a single RPC call
        }

    def ownership_authorities(self, address: str) -> Dict[str, Any]:
        mint = self.validate_address(address)
        with httpx.Client() as client:
            info = scanner.fetch_mint_info(client, mint)
        return {
            "mint_authority": info.get("mint_authority"),
            "freeze_authority": info.get("freeze_authority"),
        }

    def holders(self, address: str, limit: int = 20) -> Dict[str, Any]:
        mint = self.validate_address(address)
        warnings: List[str] = []
        with httpx.Client() as client:
            try:
                mint_info = scanner.fetch_mint_info(client, mint)
            except Exception:
                mint_info = None
            holder_list = scanner._build_holders(client, mint, mint_info, warnings)
        return {"holders": holder_list[:limit], "warnings": warnings}

    def liquidity(self, address: str) -> Dict[str, Any]:
        mint = self.validate_address(address)
        with httpx.Client() as client:
            dex = scanner.fetch_dexscreener(client, mint)
            pairs = dex.get("pairs") or []
            lp = scanner.fetch_lp_burn_data(client, pairs)
        return {
            "liquidity_usd": dex.get("total_liquidity_usd"),
            "pool_reserves": pairs,
            "lp_locked": lp.get("locked_pct"),
            "lp_burned": lp.get("burned_pct"),
            "lp_detail": lp.get("detail"),
        }

    def honeypot_sim(self, address: str) -> Dict[str, Any]:
        mint = self.validate_address(address)
        from services.honeypot import analyze_honeypot
        report = self.scan(mint)
        hp = analyze_honeypot(mint, report) or {}
        return {
            "buy_ok": hp.get("buy_ok"),
            "sell_ok": hp.get("sell_ok"),
            "tax_buy": hp.get("tax_buy"),
            "tax_sell": hp.get("tax_sell"),
            "raw": hp,
        }

    def bundle_check(self, address: str) -> Dict[str, Any]:
        light = scanner.fetch_holders_only(self.validate_address(address))
        from services.bundle_detector import analyze_bundles
        return analyze_bundles(light.get("holders") or [],
                               float(light.get("token_supply") or 0))

    def deployer_history(self, address: str) -> Dict[str, Any]:
        mint = self.validate_address(address)
        with httpx.Client() as client:
            depl = scanner.fetch_deployer(client, mint) or {}
            addr = depl.get("deployer")
            history = scanner.fetch_deployer_history(client, addr) if addr else {}
        return {
            "deployer": depl.get("deployer"),
            "first_signature": depl.get("first_signature"),
            "block_time": depl.get("block_time"),
            "prior_deployments": (history or {}).get("initialize_mint_in_sample"),
            "history": history,
        }

    def wash_trade(self, address: str) -> Dict[str, Any]:
        mint = self.validate_address(address)
        from services.volume_authenticity import analyze as analyze_volume
        with httpx.Client() as client:
            dex = scanner.fetch_dexscreener(client, mint)
        primary = (dex.get("primary_pair") or {}) if isinstance(dex, dict) else {}
        pair_addr = primary.get("pairAddress") or ""
        return analyze_volume(mint=mint, dexscreener_block=dex, pair_address=pair_addr)
