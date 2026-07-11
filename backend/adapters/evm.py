"""EVM chain adapters (Phase 1 stubs, config-driven).

One class per EVM chain. All checks raise ``NotImplementedError`` for Phase 1,
but the ``CONFIG`` table for each chain is fully populated so Phase 2 can wire
RPC / explorer / DEX access without re-researching endpoints.

Design intent: EVM chains share one implementation body (multicall for
ownership + holders via explorer API + honeypot via eth_call simulation). In
Phase 2 the shared logic should live in a ``_BaseEVMAdapter`` and each chain
class just supplies ``CONFIG``. For now they subclass ``StubAdapter``.

EVM ``ownership_authorities`` normalizes to:
    {owner_renounced, mint_callable, upgradeable_proxy}
(vs Solana's {mint_authority, freeze_authority}). The scoring engine reads
generic report keys, so each adapter is responsible for translating its
native ownership model into the report shape core.scoring expects.
"""
from __future__ import annotations

from typing import Any, Dict

from adapters.base import StubAdapter, register

# Shared explorer/DEX defaults reused across the EVM config tables.
_GOPLUS = "https://api.gopluslabs.io/api/v1/token_security"


@register
class EthereumAdapter(StubAdapter):
    chain = "eth"
    display_name = "Ethereum"
    CONFIG: Dict[str, Any] = {
        "chain_id": 1,
        "native_gas": "ETH",
        "type": "Ethereum L1, EVM",
        "rpc": "https://eth-mainnet.g.alchemy.com/v2/{API_KEY}",
        "public_rpc": "https://ethereum-rpc.publicnode.com",
        "explorer": "https://etherscan.io",
        "explorer_api": "https://api.etherscan.io/api",
        "dex": "uniswap-v2/v3",
        "holders_source": "etherscan",
        "honeypot_source": _GOPLUS,
        "address_format": "0x + 40 hex",
    }


@register
class BaseAdapter(StubAdapter):
    chain = "base"
    display_name = "Base"
    CONFIG: Dict[str, Any] = {
        "chain_id": 8453,
        "native_gas": "ETH",
        "type": "OP-Stack L2 on Ethereum, EVM",
        "rpc": "https://base-mainnet.g.alchemy.com/v2/{API_KEY}",
        "public_rpc": "https://mainnet.base.org",
        "explorer": "https://basescan.org",
        "explorer_api": "https://api.basescan.org/api",
        "dex": "uniswap-v3/aerodrome",
        "holders_source": "basescan",
        "honeypot_source": _GOPLUS,
        "address_format": "0x + 40 hex",
    }


@register
class BscAdapter(StubAdapter):
    chain = "bsc"
    display_name = "BNB Smart Chain"
    CONFIG: Dict[str, Any] = {
        "chain_id": 56,
        "native_gas": "BNB",
        "type": "BNB Smart Chain L1, EVM",
        "rpc": "https://bnb-mainnet.g.alchemy.com/v2/{API_KEY}",
        "public_rpc": "https://bsc-dataseed.bnbchain.org",
        "explorer": "https://bscscan.com",
        "explorer_api": "https://api.bscscan.com/api",
        "dex": "pancakeswap-v2/v3",
        "holders_source": "bscscan",
        "honeypot_source": _GOPLUS,
        "address_format": "0x + 40 hex",
    }


@register
class RobinhoodAdapter(StubAdapter):
    chain = "robinhood"
    display_name = "Robinhood Chain"
    CONFIG: Dict[str, Any] = {
        "chain_id": 4663,
        "testnet_chain_id": 46630,
        "native_gas": "ETH",
        "type": "Arbitrum L2 on Ethereum, EVM-compatible",
        "rpc": "https://robinhood-mainnet.g.alchemy.com/v2/{API_KEY}",
        "public_rpc": "https://rpc.mainnet.chain.robinhood.com",
        "explorer": "https://robinhoodchain.blockscout.com",
        # Blockscout API is free and exposes holders.
        "explorer_api": "https://robinhoodchain.blockscout.com/api",
        "holders_source": "blockscout",
        "dex": "uniswap",
        # DexScreener / GoPlus may not index this chain yet — market data and
        # honeypot sims will likely need direct on-chain calls in Phase 2.
        "honeypot_source": None,
        "market_data_indexed": False,
        "address_format": "0x + 40 hex",
        # Phase 2 signal to wire: distinguish OFFICIAL Robinhood tokenized-stock
        # tokens from random deploys — the top scam vector on this chain. Needs
        # an allowlist of official token contracts (source TBD: Robinhood API /
        # on-chain registry).
        "official_token_allowlist": None,
        "notes": (
            "Tokenized-stock chain. Primary scam vector = fake/unofficial "
            "tokenized-stock deploys impersonating official ones. Prioritize "
            "official-token verification over generic EVM checks."
        ),
    }
