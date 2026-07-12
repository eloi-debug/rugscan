"""TRON chain adapter (Phase 1 stub)."""
from __future__ import annotations

from typing import Any, Dict

from adapters.base import StubAdapter, register


@register
class TronAdapter(StubAdapter):
    chain = "tron"
    display_name = "TRON"
    CONFIG: Dict[str, Any] = {
        "chain_id": "tron-mainnet",
        "native_gas": "TRX",
        "type": "TRON L1 (TVM, EVM-like)",
        "rpc": "https://api.trongrid.io",
        "public_rpc": "https://api.trongrid.io",
        "explorer": "https://tronscan.org",
        "explorer_api": "https://apilist.tronscanapi.com/api",
        "dex": "sunswap",
        "holders_source": "tronscan",
        "token_standard": "TRC-20",
        "address_format": "base58 (T...) / 41-hex",
    }
