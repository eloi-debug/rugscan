"""Chain adapter interface + registry.

Every chain the scanner supports implements :class:`ChainAdapter`. The
chain-agnostic scoring engine (``core.scoring.compute_risk``) consumes a
normalized *report dict* that an adapter assembles from these methods, so a
0-100 score means the same thing on every chain.

Adapter method contract (all take the token/contract ``address`` as a string
and return plain JSON-able dicts):

  token_meta(address)            -> {name, symbol, decimals, supply, total_holders}
  ownership_authorities(address) -> Solana: {mint_authority, freeze_authority}
                                    EVM:    {owner_renounced, mint_callable,
                                             upgradeable_proxy}
  holders(address, limit)        -> {holders: [{address, amount, pct, label,
                                     is_lp, is_insider}, ...]}
  liquidity(address)             -> {liquidity_usd, pool_reserves, lp_locked,
                                     lp_burned}
  honeypot_sim(address)          -> {buy_ok, sell_ok, tax_buy, tax_sell}
  bundle_check(address)          -> {same_block_buys, amounts, ...}
  deployer_history(address)      -> {prior_deployments, funded_by, time_on_chain}
  wash_trade(address)            -> {band, score, signals}

  scan(address, **kwargs)        -> the full normalized report dict, including
                                    the "risk" block from core.scoring. This is
                                    what the /scan route returns.

For Phase 1 only :class:`~adapters.solana.SolanaAdapter` implements these for
real (ported from the existing scanner). The other adapters subclass
:class:`StubAdapter`, which raises ``NotImplementedError`` from every method
but still carries a populated ``CONFIG`` table and registers itself so the API
can return a clean HTTP 501.
"""
from __future__ import annotations

from abc import ABC, abstractmethod
from typing import Any, Dict, List, Type


class ChainAdapter(ABC):
    """Interface every chain adapter must implement."""

    # Registry key, e.g. "solana", "base", "bsc". Lowercase.
    chain: str = ""
    # Human-readable name for API messages.
    display_name: str = ""
    # Whether the granular checks + scan() are actually implemented. Stub
    # adapters set this False so the API returns HTTP 501.
    IMPLEMENTED: bool = False
    # Per-chain config (RPC URLs, explorer, DEX, chain id, ...). Populated by
    # every adapter, including stubs, so Phase 2 has a wiring table ready.
    CONFIG: Dict[str, Any] = {}

    # -- normalized check surface -------------------------------------------
    @abstractmethod
    def token_meta(self, address: str) -> Dict[str, Any]:
        ...

    @abstractmethod
    def ownership_authorities(self, address: str) -> Dict[str, Any]:
        ...

    @abstractmethod
    def holders(self, address: str, limit: int = 20) -> Dict[str, Any]:
        ...

    @abstractmethod
    def liquidity(self, address: str) -> Dict[str, Any]:
        ...

    @abstractmethod
    def honeypot_sim(self, address: str) -> Dict[str, Any]:
        ...

    @abstractmethod
    def bundle_check(self, address: str) -> Dict[str, Any]:
        ...

    @abstractmethod
    def deployer_history(self, address: str) -> Dict[str, Any]:
        ...

    @abstractmethod
    def wash_trade(self, address: str) -> Dict[str, Any]:
        ...

    # -- orchestration ------------------------------------------------------
    @abstractmethod
    def scan(self, address: str, **kwargs: Any) -> Dict[str, Any]:
        """Assemble the normalized report and attach the risk score."""
        ...


class StubAdapter(ChainAdapter):
    """Base for not-yet-implemented chains.

    Subclasses only need to set ``chain``, ``display_name`` and ``CONFIG``.
    Every interface method raises ``NotImplementedError`` so nothing can
    silently return an empty/valid-looking report.
    """

    IMPLEMENTED = False

    def _nyi(self, method: str) -> "NotImplementedError":
        return NotImplementedError(
            f"{self.display_name or self.chain} adapter: {method}() is not "
            f"implemented yet (Phase 1 stub)."
        )

    def token_meta(self, address: str) -> Dict[str, Any]:
        raise self._nyi("token_meta")

    def ownership_authorities(self, address: str) -> Dict[str, Any]:
        raise self._nyi("ownership_authorities")

    def holders(self, address: str, limit: int = 20) -> Dict[str, Any]:
        raise self._nyi("holders")

    def liquidity(self, address: str) -> Dict[str, Any]:
        raise self._nyi("liquidity")

    def honeypot_sim(self, address: str) -> Dict[str, Any]:
        raise self._nyi("honeypot_sim")

    def bundle_check(self, address: str) -> Dict[str, Any]:
        raise self._nyi("bundle_check")

    def deployer_history(self, address: str) -> Dict[str, Any]:
        raise self._nyi("deployer_history")

    def wash_trade(self, address: str) -> Dict[str, Any]:
        raise self._nyi("wash_trade")

    def scan(self, address: str, **kwargs: Any) -> Dict[str, Any]:
        raise self._nyi("scan")


# ---------------------------------------------------------------------------
# Registry
# ---------------------------------------------------------------------------
_REGISTRY: Dict[str, ChainAdapter] = {}


def register(adapter_cls: Type[ChainAdapter]) -> Type[ChainAdapter]:
    """Class decorator: instantiate and register an adapter by its ``chain``."""
    key = (adapter_cls.chain or "").lower().strip()
    if not key:
        raise ValueError(f"{adapter_cls.__name__} must set a `chain` key")
    _REGISTRY[key] = adapter_cls()
    return adapter_cls


def get_adapter(chain: str) -> ChainAdapter:
    """Return the registered adapter for ``chain``.

    Raises :class:`KeyError` if the chain is entirely unknown (not even a
    stub exists). Callers should map that to HTTP 501.
    """
    return _REGISTRY[(chain or "").lower().strip()]


def supported_chains() -> List[str]:
    """Chains that are fully implemented (scan() works)."""
    return sorted(k for k, a in _REGISTRY.items() if a.IMPLEMENTED)


def known_chains() -> List[str]:
    """All registered chains, implemented or stubbed."""
    return sorted(_REGISTRY.keys())
