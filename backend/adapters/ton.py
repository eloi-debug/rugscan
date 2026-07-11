"""TON chain adapter (Phase 1 stub)."""
from __future__ import annotations

from typing import Any, Dict

from adapters.base import StubAdapter, register


@register
class TonAdapter(StubAdapter):
    chain = "ton"
    display_name = "TON"
    CONFIG: Dict[str, Any] = {
        "chain_id": "ton-mainnet",
        "native_gas": "TON",
        "type": "The Open Network L1 (non-EVM, actor model)",
        "rpc": "https://toncenter.com/api/v2/jsonRPC",
        "public_rpc": "https://toncenter.com/api/v2/jsonRPC",
        "explorer": "https://tonviewer.com",
        "explorer_api": "https://tonapi.io/v2",
        "dex": "ston.fi/dedust",
        "holders_source": "tonapi",
        "token_standard": "Jetton",
        "address_format": "EQ.../UQ... (base64url)",
        "notes": (
            "Non-EVM. Jetton master/wallet split means ownership + holder "
            "logic differs substantially from EVM and Solana; not a simple "
            "config swap."
        ),
    }
