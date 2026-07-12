"""Hyperliquid chain adapter (Phase 1 stub)."""
from __future__ import annotations

from typing import Any, Dict

from adapters.base import StubAdapter, register


@register
class HyperliquidAdapter(StubAdapter):
    chain = "hyperliquid"
    display_name = "Hyperliquid"
    CONFIG: Dict[str, Any] = {
        "chain_id": 999,  # HyperEVM mainnet
        "native_gas": "HYPE",
        "type": "Hyperliquid L1 (HyperCore) + HyperEVM",
        "rpc": "https://rpc.hyperliquid.xyz/evm",
        "public_rpc": "https://rpc.hyperliquid.xyz/evm",
        "info_api": "https://api.hyperliquid.xyz/info",
        "explorer": "https://hyperevmscan.io",
        "dex": "hyperswap/native-clob",
        "holders_source": "hyperevmscan",
        "address_format": "0x + 40 hex (HyperEVM)",
        "notes": (
            "Dual environment: native HyperCore order book + EVM-compatible "
            "HyperEVM. Token risk model spans both; EVM checks alone are "
            "insufficient."
        ),
    }
