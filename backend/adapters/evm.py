"""EVM chain adapters (Phase 2: Robinhood Chain is a real implementation).

One config row per EVM chain lives in the module-level :data:`CONFIG` dict,
keyed by chain slug. A single implementation body — :class:`_BaseEVMAdapter` —
drives every chain from its row using raw JSON-RPC (``eth_call`` /
``eth_getLogs`` / ``eth_getStorageAt`` / ``eth_getCode``) via
:mod:`core.rpc` plus the free Blockscout REST API. No web3.py / eth-account:
stdlib + ``requests`` only (Phase 1 no-new-deps constraint).

For Phase 2 only ``robinhood`` has ``IMPLEMENTED = True``. ``base`` / ``bsc`` /
``eth`` remain config-only rows (``IMPLEMENTED = False``) so the API returns a
clean HTTP 501 for them; Phase 3 flips them on by filling their rows.

Ownership normalization (vs Solana's ``{mint_authority, freeze_authority}``):
the scoring engine reads the generic ``mint_info`` keys, so this adapter maps
EVM ownership into them — ``mint_authority`` carries the owner address when the
token is still owner-mintable, and ``freeze_authority`` carries the proxy admin
when the contract is an upgradeable proxy (owner can swap the logic). Both are
``None`` (i.e. "pass") when renounced / immutable.

Robinhood RWA signal (the highest-value check on this chain):
  * allowlisted official stock tokens are custodied/upgradeable *by design* —
    their upgradeable/owner penalties are relaxed (``is_official_rwa``);
  * a NON-allowlisted contract whose symbol matches a known stock ticker is
    almost certainly impersonating an official token — a heavy risk-modifier
    penalty is applied (``rwa_impersonation``).
"""
from __future__ import annotations

import logging
import os
import re
from typing import Any, Dict, List, Optional, Tuple

from adapters.base import ChainAdapter, register
from core import cache
from core import rpc as ethrpc
from core.rpc import Blockscout, EthRpc

log = logging.getLogger("rugscan.evm")

_HEX40_RE = re.compile(r"^0x[0-9a-fA-F]{40}$")

# 5-minute result cache (Phase 2 requirement). Overridable via env.
SCAN_CACHE_TTL = int(os.environ.get("EVM_SCAN_CACHE_TTL", "300"))
# Rough ETH price fallback used only when DexScreener has no USD liquidity and
# we must value on-chain reserves ourselves. Documented approximation.
DEFAULT_ETH_PRICE_USD = float(os.environ.get("EVM_ETH_PRICE_USD", "3000"))

# Common US stock tickers used to catch impersonation of tokenized stocks.
_COMMON_STOCK_TICKERS = {
    "TSLA", "NVDA", "AAPL", "MSFT", "AMZN", "GOOGL", "GOOG", "META", "COIN",
    "SPCX", "SPY", "QQQ", "NFLX", "AMD", "INTC", "DIS", "BABA", "PLTR", "GME",
    "AMC", "HOOD", "BRK", "JPM", "V", "MA", "NKE", "KO", "PEP", "WMT", "USDG",
}

# LP locker contracts by chain (extend per chain as they're identified).
_KNOWN_LOCKERS: Dict[str, Dict[str, str]] = {"robinhood": {}}


# ---------------------------------------------------------------------------
# Per-chain config table.
# ---------------------------------------------------------------------------
CONFIG: Dict[str, Dict[str, Any]] = {
    "robinhood": {
        "display_name": "Robinhood Chain",
        "chain_id": 4663,
        "testnet_chain_id": 46630,
        "native_gas": "ETH",
        "type": "Arbitrum Orbit L2, EVM-compatible",
        "rpc_env": "ALCHEMY_API_KEY",
        "alchemy_rpc_tmpl": "https://robinhood-mainnet.g.alchemy.com/v2/{key}",
        "public_rpc": "https://rpc.mainnet.chain.robinhood.com",
        "blockscout_base": "https://robinhoodchain.blockscout.com",
        "explorer": "https://robinhoodchain.blockscout.com",
        "weth": "derive",
        "uniswap_v2_factory": "0x8bceaa40b9acdfaedf85adf4ff01f5ad6517937f",
        "uniswap_v2_router": "0x89e5db8b5aa49aa85ac63f691524311aeb649eba",
        "uniswap_v3_factory": "0x1f7d7550b1b028f7571e69a784071f0205fd2efa",
        "uniswap_v3_router": "0xcaf681a66d020601342297493863e78c959e5cb2",
        "universal_router": "0x8876789976decbfcbbbe364623c63652db8c0904",
        "permit2": "0x000000000022D473030F116dDEE9F6B43aC78BA3",
        "v4_pool_manager": "0x8366a39cc670b4001a1121b8f6a443a643e40951",
        "v3_fee_tiers": [3000, 500, 100],
        # Official Robinhood tokenized-stock allowlist (verified on-chain).
        "official_tokens": {
            "TSLA": "0x322F0929c4625eD5bAd873c95208D54E1c003b2d",
            "NVDA": "0xd0601CE157Db5bdC3162BbaC2a2C8aF5320D9EEC",
            "AAPL": "0xaF3D76f1834A1d425780943C99Ea8A608f8a93f9",
            "MSFT": "0xe93237C50D904957Cf27E7B1133b510C669c2e74",
            "AMZN": "0x12f190a9F9d7D37a250758b26824B97CE941bF54",
            "GOOGL": "0x2e0847E8910a9732eB3fb1bb4b70a580ADAD4FE3",
            "META": "0xc0D6457C16Cc70d6790Dd43521C899C87ce02f35",
            "COIN": "0x6330D8C3178a418788dF01a47479c0ce7CCF450b",
            "SPCX": "0x4a0E65A3EcceC6dBe60AE065F2e7bb85Fae35eEa",
            "SPY": "0x117cc2133c37B721F49dE2A7a74833232B3B4C0C",
            "QQQ": "0xD5f3879160bc7c32ebb4dC785F8a4F505888de68",
            "USDG": "0x5fc5360D0400a0Fd4f2af552ADD042D716F1d168",
        },
        "address_format": "0x + 40 hex",
        "IMPLEMENTED": True,
    },
    # ---- Phase 3 config-only rows (left unimplemented) -------------------
    "eth": {
        "display_name": "Ethereum",
        "chain_id": 1,
        "native_gas": "ETH",
        "type": "Ethereum L1, EVM",
        "rpc_env": "ALCHEMY_API_KEY",
        "alchemy_rpc_tmpl": "https://eth-mainnet.g.alchemy.com/v2/{key}",
        "public_rpc": "https://ethereum-rpc.publicnode.com",
        "blockscout_base": "https://eth.blockscout.com",
        "explorer": "https://etherscan.io",
        "weth": "0xC02aaA39b223FE8D0A0e5C4F27eAD9083C756Cc2",
        "uniswap_v2_factory": "0x5C69bEe701ef814a2B6a3EDD4B1652CB9cc5aA6f",
        "uniswap_v2_router": "0x7a250d5630B4cF539739dF2C5dAcb4c659F2488D",
        "uniswap_v3_factory": "0x1F98431c8aD98523631AE4a59f267346ea31F984",
        "uniswap_v3_router": "0x68b3465833fb72A70ecDF485E0e4C7bD8665Fc45",
        "v3_fee_tiers": [3000, 500, 100, 10000],
        "official_tokens": {},
        "address_format": "0x + 40 hex",
        "IMPLEMENTED": False,
    },
    "base": {
        "display_name": "Base",
        "chain_id": 8453,
        "native_gas": "ETH",
        "type": "OP-Stack L2, EVM",
        "rpc_env": "ALCHEMY_API_KEY",
        "alchemy_rpc_tmpl": "https://base-mainnet.g.alchemy.com/v2/{key}",
        "public_rpc": "https://mainnet.base.org",
        "blockscout_base": "https://base.blockscout.com",
        "explorer": "https://basescan.org",
        "weth": "0x4200000000000000000000000000000000000006",
        "uniswap_v2_factory": "0x8909Dc15e40173Ff4699343b6eB8132c65e18eC6",
        "uniswap_v2_router": "0x4752ba5DBc23f44D87826276BF6Fd6b1C372aD24",
        "uniswap_v3_factory": "0x33128a8fC17869897dcE68Ed026d694621f6FDfD",
        "uniswap_v3_router": "0x2626664c2603336E57B271c5C0b26F421741e481",
        "v3_fee_tiers": [3000, 500, 100, 10000],
        "official_tokens": {},
        "address_format": "0x + 40 hex",
        "IMPLEMENTED": False,
    },
    "bsc": {
        "display_name": "BNB Smart Chain",
        "chain_id": 56,
        "native_gas": "BNB",
        "type": "BNB Smart Chain L1, EVM",
        "rpc_env": "ALCHEMY_API_KEY",
        "alchemy_rpc_tmpl": "https://bnb-mainnet.g.alchemy.com/v2/{key}",
        "public_rpc": "https://bsc-dataseed.bnbchain.org",
        "blockscout_base": "https://bscscan.com",
        "explorer": "https://bscscan.com",
        "weth": "0xbb4CdB9CBd36B01bD1cBaEBF2De08d9173bc095c",  # WBNB
        "uniswap_v2_factory": "0xcA143Ce32Fe78f1f7019d7d551a6402fC5350c73",  # Pancake V2
        "uniswap_v2_router": "0x10ED43C718714eb63d5aA57B78B54704E256024E",
        "uniswap_v3_factory": "0x0BFbCF9fa4f9C56B0F40a671Ad40E0805A091865",
        "uniswap_v3_router": "0x1b81D678ffb9C0263b24A97847620C99d213eB14",
        "v3_fee_tiers": [2500, 500, 100, 10000],
        "official_tokens": {},
        "address_format": "0x + 40 hex",
        "IMPLEMENTED": False,
    },
}


class InvalidAddressError(ValueError):
    """Raised when a token address is not a valid EVM contract address."""


# ---------------------------------------------------------------------------
# Shared implementation body.
# ---------------------------------------------------------------------------
class _BaseEVMAdapter(ChainAdapter):
    """Config-driven EVM adapter. Subclasses set ``chain`` (a key in CONFIG)."""

    def __init__(self) -> None:
        self.cfg: Dict[str, Any] = CONFIG.get(self.chain, {})
        self.display_name = self.cfg.get("display_name", self.chain)
        self.IMPLEMENTED = bool(self.cfg.get("IMPLEMENTED"))
        self.CONFIG = self.cfg
        # Lower-cased official address set + ticker set for O(1) lookups.
        self._official_addrs = {
            v.lower() for v in (self.cfg.get("official_tokens") or {}).values()
        }
        self._official_tickers = {
            k.upper() for k in (self.cfg.get("official_tokens") or {}).keys()
        }
        self._impersonation_tickers = _COMMON_STOCK_TICKERS | self._official_tickers

    # -- transport factories ------------------------------------------------
    def _rpc_url(self) -> str:
        key = os.environ.get(self.cfg.get("rpc_env", "ALCHEMY_API_KEY") or "")
        tmpl = self.cfg.get("alchemy_rpc_tmpl")
        if key and tmpl:
            return tmpl.format(key=key)
        return self.cfg.get("public_rpc") or ""

    def _rpc(self) -> EthRpc:
        # Public RPCs are rate-limited; space requests when no Alchemy key.
        has_key = bool(os.environ.get(self.cfg.get("rpc_env", "") or ""))
        return EthRpc(self._rpc_url(), min_interval=0.0 if has_key else 0.2)

    def _blockscout(self) -> Blockscout:
        return Blockscout(
            self.cfg.get("blockscout_base", ""),
            api_key=os.environ.get("BLOCKSCOUT_API_KEY"),
        )

    # -- validation ---------------------------------------------------------
    def validate_address(self, address: str) -> str:
        address = (address or "").strip()
        if not _HEX40_RE.match(address):
            raise InvalidAddressError("Invalid EVM contract address format.")
        return address

    # -- RWA signal helpers -------------------------------------------------
    def is_official_rwa(self, address: str) -> bool:
        return address.lower() in self._official_addrs

    def _symbol_is_ticker(self, symbol: Optional[str]) -> bool:
        if not symbol:
            return False
        s = re.sub(r"[^A-Za-z0-9]", "", symbol).upper()
        return s in self._impersonation_tickers

    # =====================================================================
    # Granular normalized checks (each opens its own transport).
    # =====================================================================
    def token_meta(self, address: str) -> Dict[str, Any]:
        token = self.validate_address(address)
        return self._token_meta(self._rpc(), self._blockscout(), token, [])

    def _token_meta(self, rpc: EthRpc, bs: Blockscout, token: str,
                    warnings: List[str]) -> Dict[str, Any]:
        name = symbol = None
        decimals = None
        supply_raw = 0
        try:
            name = ethrpc.dec_string(rpc.eth_call(token, ethrpc.SEL_NAME, soft=True) or "")
            symbol = ethrpc.dec_string(rpc.eth_call(token, ethrpc.SEL_SYMBOL, soft=True) or "")
            dec_hex = rpc.eth_call(token, ethrpc.SEL_DECIMALS, soft=True)
            decimals = ethrpc.dec_uint(dec_hex) if dec_hex else None
            sup_hex = rpc.eth_call(token, ethrpc.SEL_TOTAL_SUPPLY, soft=True)
            supply_raw = ethrpc.dec_uint(sup_hex) if sup_hex else 0
        except Exception as e:  # noqa: BLE001
            warnings.append(f"token_meta: {e}")
        total_holders = None
        info = bs.token_info(token) or {}
        if isinstance(info, dict):
            hc = info.get("holders") or info.get("holders_count")
            try:
                total_holders = int(hc) if hc is not None else None
            except (TypeError, ValueError):
                total_holders = None
        return {
            "name": name,
            "symbol": symbol,
            "decimals": decimals,
            "supply": supply_raw,      # raw units (matches holder amounts)
            "supply_raw": supply_raw,
            "total_holders": total_holders,
        }

    def ownership_authorities(self, address: str) -> Dict[str, Any]:
        token = self.validate_address(address)
        return self._ownership(self._rpc(), token, [])

    def _ownership(self, rpc: EthRpc, token: str,
                   warnings: List[str]) -> Dict[str, Any]:
        owner = None
        owner_hex = rpc.eth_call(token, ethrpc.SEL_OWNER, soft=True)
        if not owner_hex or owner_hex == "0x":
            owner_hex = rpc.eth_call(token, ethrpc.SEL_GET_OWNER, soft=True)
        if owner_hex and owner_hex != "0x":
            owner = ethrpc.dec_address(owner_hex)
        owner_renounced = (owner is None) or owner.lower() in (
            ethrpc.ZERO_ADDRESS, ethrpc.DEAD_ADDRESS)

        # EIP-1967 upgradeable-proxy admin/impl slots.
        admin = rpc.eth_get_storage_at(token, ethrpc.EIP1967_ADMIN_SLOT) or ""
        impl = rpc.eth_get_storage_at(token, ethrpc.EIP1967_IMPL_SLOT) or ""
        proxy_admin = ethrpc.dec_address(admin) if ethrpc.dec_uint(admin) else None
        upgradeable = bool(ethrpc.dec_uint(admin)) or bool(ethrpc.dec_uint(impl))

        # Mintability heuristic: mint(...) selector present in bytecode.
        code = rpc.eth_get_code(token) or "0x"
        code_hex = code.lower()
        mint_callable = any(sel in code_hex for sel in ethrpc.MINT_SELECTORS)

        return {
            "owner": owner,
            "owner_renounced": owner_renounced,
            "upgradeable_proxy": upgradeable,
            "proxy_admin": proxy_admin,
            "mint_callable": mint_callable,
        }

    def holders(self, address: str, limit: int = 20) -> Dict[str, Any]:
        token = self.validate_address(address)
        rpc = self._rpc()
        bs = self._blockscout()
        meta = self._token_meta(rpc, bs, token, [])
        pair = self._find_v2_pair(rpc, token)
        deployer = (self._deployer(rpc, bs, token, []) or {}).get("deployer")
        return self._holders(bs, token, meta.get("supply_raw") or 0,
                             pair, deployer, limit, [])

    def _holders(self, bs: Blockscout, token: str, supply: int,
                 pair: Optional[str], deployer: Optional[str],
                 limit: int, warnings: List[str]) -> Dict[str, Any]:
        data = bs.token_holders(token) or {}
        items = data.get("items") if isinstance(data, dict) else data
        holders: List[Dict[str, Any]] = []
        pair_l = (pair or "").lower()
        deployer_l = (deployer or "").lower()
        for row in (items or [])[:max(limit, 20)]:
            addr = ""
            a = row.get("address")
            if isinstance(a, dict):
                addr = a.get("hash") or ""
            elif isinstance(a, str):
                addr = a
            try:
                amt = int(row.get("value") or row.get("balance") or 0)
            except (TypeError, ValueError):
                amt = 0
            pct = (amt / supply * 100.0) if supply else None
            al = addr.lower()
            is_lp = al == pair_l and bool(pair_l)
            is_insider = al == deployer_l and bool(deployer_l)
            label = "liquidity_pool" if is_lp else ("deployer" if is_insider else None)
            holders.append({
                "address": addr, "amount": amt, "pct": pct,
                "label": label, "is_lp": is_lp, "is_insider": is_insider,
            })
        if not holders:
            warnings.append("holders: no data from Blockscout")
        return {"holders": holders, "warnings": warnings}

    def liquidity(self, address: str) -> Dict[str, Any]:
        token = self.validate_address(address)
        rpc = self._rpc()
        weth = self._weth(rpc)
        return self._liquidity(rpc, token, weth, [])

    def _weth(self, rpc: EthRpc) -> Optional[str]:
        if self.cfg.get("weth") and self.cfg["weth"] != "derive":
            return self.cfg["weth"]
        router = self.cfg.get("uniswap_v2_router")
        if not router:
            return None
        res = rpc.eth_call(router, ethrpc.SEL_WETH, soft=True)
        return ethrpc.dec_address(res) if res and res != "0x" else None

    def _find_v2_pair(self, rpc: EthRpc, token: str) -> Optional[str]:
        weth = self._weth(rpc)
        factory = self.cfg.get("uniswap_v2_factory")
        if not (weth and factory):
            return None
        data = ethrpc.enc_call(ethrpc.SEL_GET_PAIR,
                               ethrpc.enc_address(token), ethrpc.enc_address(weth))
        res = rpc.eth_call(factory, data, soft=True)
        if not res or res == "0x":
            return None
        pair = ethrpc.dec_address(res)
        return None if pair.lower() == ethrpc.ZERO_ADDRESS else pair

    def _find_v3_pool(self, rpc: EthRpc, token: str) -> Optional[str]:
        weth = self._weth(rpc)
        factory = self.cfg.get("uniswap_v3_factory")
        if not (weth and factory):
            return None
        for fee in self.cfg.get("v3_fee_tiers", [3000, 500, 100]):
            data = ethrpc.enc_call(
                ethrpc.SEL_GET_POOL, ethrpc.enc_address(token),
                ethrpc.enc_address(weth), ethrpc.enc_uint(fee))
            res = rpc.eth_call(factory, data, soft=True)
            if res and res != "0x":
                pool = ethrpc.dec_address(res)
                if pool.lower() != ethrpc.ZERO_ADDRESS:
                    return pool
        return None

    def _liquidity(self, rpc: EthRpc, token: str, weth: Optional[str],
                   warnings: List[str]) -> Dict[str, Any]:
        pair = self._find_v2_pair(rpc, token)
        v3_pool = self._find_v3_pool(rpc, token)
        liquidity_usd = 0.0
        reserves: Dict[str, Any] = {}
        source = None
        if pair and weth:
            res = rpc.eth_call(pair, ethrpc.SEL_GET_RESERVES, soft=True)
            token0_hex = rpc.eth_call(pair, ethrpc.SEL_TOKEN0, soft=True)
            if res and res != "0x":
                r0, r1, _ = ethrpc.dec_reserves(res)
                token0 = ethrpc.dec_address(token0_hex) if token0_hex else ""
                weth_reserve = r0 if token0.lower() == weth.lower() else r1
                eth_price = self._eth_price_usd(token)
                liquidity_usd = 2.0 * (weth_reserve / 1e18) * eth_price
                reserves = {"reserve0": r0, "reserve1": r1,
                            "weth_reserve": weth_reserve, "eth_price_usd": eth_price}
                source = "onchain_v2_reserves"
        # Prefer DexScreener USD liquidity if it indexes this token.
        ds_liq = self._dexscreener_liquidity(token)
        if ds_liq and ds_liq > 0:
            liquidity_usd = ds_liq
            source = "dexscreener"

        lp = self._lp_burn(rpc, pair, warnings)
        return {
            "liquidity_usd": liquidity_usd,
            "pair": pair,
            "v3_pool": v3_pool,
            "pool_reserves": reserves,
            "liquidity_source": source,
            "lp_locked": lp.get("locked_pct"),
            "lp_burned": lp.get("burned_pct"),
            "lp_burn": lp,
        }

    def _dexscreener_liquidity(self, token: str) -> float:
        try:
            import httpx
            from core.dexscreener import fetch_dexscreener
            with httpx.Client() as client:
                dex = fetch_dexscreener(client, token)
            return float(dex.get("total_liquidity_usd") or 0)
        except Exception:  # noqa: BLE001
            return 0.0

    def _eth_price_usd(self, token: str) -> float:
        env = os.environ.get("EVM_ETH_PRICE_USD")
        if env:
            try:
                return float(env)
            except ValueError:
                pass
        return DEFAULT_ETH_PRICE_USD

    def _lp_burn(self, rpc: EthRpc, pair: Optional[str],
                 warnings: List[str]) -> Dict[str, Any]:
        if not pair:
            return {"available": False,
                    "detail": "No V2 pair found — LP burn/lock unverified."}
        supply_hex = rpc.eth_call(pair, ethrpc.SEL_TOTAL_SUPPLY, soft=True)
        lp_supply = ethrpc.dec_uint(supply_hex) if supply_hex else 0
        if lp_supply <= 0:
            return {"available": False,
                    "detail": "LP token supply unreadable — unverified."}

        def _bal(holder: str) -> int:
            data = ethrpc.enc_call(ethrpc.SEL_BALANCE_OF, ethrpc.enc_address(holder))
            res = rpc.eth_call(pair, data, soft=True)
            return ethrpc.dec_uint(res) if res else 0

        burned = _bal(ethrpc.DEAD_ADDRESS) + _bal(ethrpc.ZERO_ADDRESS)
        burned_pct = burned / lp_supply * 100.0
        locked = 0
        lockers = _KNOWN_LOCKERS.get(self.chain, {})
        locker_name = None
        for laddr, lname in lockers.items():
            bal = _bal(laddr)
            if bal > 0:
                locked += bal
                locker_name = lname
        locked_pct = locked / lp_supply * 100.0
        unlocked_pct = max(0.0, 100.0 - burned_pct - locked_pct)
        if burned_pct >= 90:
            detail = f"{burned_pct:.1f}% of LP burned."
        elif locked_pct >= 80:
            detail = f"{locked_pct:.1f}% of LP locked ({locker_name})."
        else:
            detail = (f"LP mostly unlocked: {burned_pct:.1f}% burned, "
                      f"{locked_pct:.1f}% locked, no lock found for the rest.")
        return {
            "available": True,
            "burned_pct": burned_pct,
            "locked_pct": locked_pct,
            "unlocked_pct": unlocked_pct,
            "locker": locker_name,
            "detail": detail,
        }

    def honeypot_sim(self, address: str) -> Dict[str, Any]:
        token = self.validate_address(address)
        rpc = self._rpc()
        weth = self._weth(rpc)
        pair = self._find_v2_pair(rpc, token)
        bs = self._blockscout()
        top_holder = None
        hres = self._holders(bs, token, 0, pair, None, 20, [])
        for h in hres.get("holders", []):
            if not h.get("is_lp"):
                top_holder = h.get("address")
                break
        return self._honeypot(rpc, token, weth, pair, top_holder, [])

    def _honeypot(self, rpc: EthRpc, token: str, weth: Optional[str],
                  pair: Optional[str], top_holder: Optional[str],
                  warnings: List[str]) -> Dict[str, Any]:
        out: Dict[str, Any] = {
            "buy_ok": None, "sell_ok": None, "tax_buy": None, "tax_sell": None,
            "round_trip_loss_pct": None, "can_sell": None, "verdict": "unknown",
            "reasons": [],
        }
        router = self.cfg.get("uniswap_v2_router")
        if not (router and weth and pair):
            out["reasons"].append("No V2 router/pair — sim skipped.")
            return out

        # Buy sim: swapExactETHForTokens(0, [weth, token], from, deadline).
        buy_amount = int(0.01 * 1e18)
        arb_from = "0x000000000000000000000000000000000000c0de"
        head, tail = ethrpc.enc_address_array([weth, token], head_offset_words=4)
        deadline = ethrpc.enc_uint(2**32)
        buy_data = ethrpc.enc_call(
            ethrpc.SEL_SWAP_EXACT_ETH,
            ethrpc.enc_uint(0), head, ethrpc.enc_address(arb_from), deadline, tail)
        buy_res = rpc.eth_call(router, buy_data, from_=arb_from,
                               value=buy_amount, soft=True)
        out["buy_ok"] = buy_res is not None and buy_res != "0x"

        # Sell sim: token.transfer(pair, amt) from a real top holder. A revert
        # on the transfer path is the classic sell-blocked honeypot signature.
        if top_holder:
            xfer = ethrpc.enc_call(
                ethrpc.SEL_TRANSFER, ethrpc.enc_address(pair), ethrpc.enc_uint(1))
            sell_res = rpc.eth_call(token, xfer, from_=top_holder, soft=True)
            out["sell_ok"] = sell_res is not None and sell_res != "0x"
        else:
            out["reasons"].append("No non-LP holder to simulate a sell from.")

        # Tax proxy: round-trip getAmountsOut (weth->token->weth), pure math.
        loss_pct = self._round_trip_loss(rpc, router, weth, token)
        if loss_pct is not None:
            out["round_trip_loss_pct"] = round(loss_pct, 2)
            out["tax_sell"] = round(loss_pct, 2)

        out["can_sell"] = out["sell_ok"]
        if out["sell_ok"] is False:
            out["verdict"] = "honeypot"
            out["reasons"].append("Sell-path transfer reverts — tokens cannot be sold.")
        elif out["buy_ok"] is False:
            out["verdict"] = "unknown"
            out["reasons"].append("Buy simulation reverts — sell side inconclusive.")
        elif loss_pct is not None and loss_pct >= 80:
            out["verdict"] = "honeypot"
            out["reasons"].append(f"Round-trip loss {loss_pct:.1f}% — extreme tax.")
        elif loss_pct is not None and loss_pct >= 30:
            out["verdict"] = "suspicious"
            out["reasons"].append(f"Round-trip loss {loss_pct:.1f}% — high tax/slippage.")
        elif out["sell_ok"]:
            out["verdict"] = "safe"
            out["reasons"].append("Sell-path transfer succeeds in simulation.")
        return out

    def _round_trip_loss(self, rpc: EthRpc, router: str, weth: str,
                         token: str) -> Optional[float]:
        amount_in = int(0.01 * 1e18)
        head, tail = ethrpc.enc_address_array([weth, token], head_offset_words=2)
        d1 = ethrpc.enc_call(ethrpc.SEL_GET_AMOUNTS_OUT, ethrpc.enc_uint(amount_in), head, tail)
        r1 = rpc.eth_call(router, d1, soft=True)
        amts1 = ethrpc.dec_uint_array(r1) if r1 else []
        if len(amts1) < 2 or amts1[-1] == 0:
            return None
        token_out = amts1[-1]
        head2, tail2 = ethrpc.enc_address_array([token, weth], head_offset_words=2)
        d2 = ethrpc.enc_call(ethrpc.SEL_GET_AMOUNTS_OUT, ethrpc.enc_uint(token_out), head2, tail2)
        r2 = rpc.eth_call(router, d2, soft=True)
        amts2 = ethrpc.dec_uint_array(r2) if r2 else []
        if len(amts2) < 2:
            return None
        weth_back = amts2[-1]
        loss = 1.0 - (weth_back / amount_in)
        return max(0.0, min(100.0, loss * 100.0))

    def bundle_check(self, address: str) -> Dict[str, Any]:
        token = self.validate_address(address)
        rpc = self._rpc()
        bs = self._blockscout()
        pair = self._find_v2_pair(rpc, token)
        dep = self._deployer(rpc, bs, token, [])
        return self._bundles(rpc, pair, dep.get("block_number"), 0, [])

    def _bundles(self, rpc: EthRpc, pair: Optional[str],
                 deploy_block: Optional[int], supply: int,
                 warnings: List[str]) -> Dict[str, Any]:
        if not pair or deploy_block is None:
            return {"status": "INSUFFICIENT_DATA",
                    "detail": "No pair / deploy block to inspect."}
        logs = rpc.eth_get_logs(pair, [ethrpc.TOPIC_V2_SWAP],
                                deploy_block, deploy_block + 5, chunk=6)
        if not logs:
            return {"status": "INSUFFICIENT_DATA",
                    "detail": "No swaps in the first blocks after deploy."}
        by_block: Dict[str, int] = {}
        recipients = set()
        for lg in logs:
            blk = lg.get("blockNumber")
            by_block[blk] = by_block.get(blk, 0) + 1
            topics = lg.get("topics") or []
            if len(topics) >= 3:
                recipients.add(ethrpc.dec_address(topics[2]))
        max_same_block = max(by_block.values()) if by_block else 0
        high_clusters = sum(1 for c in by_block.values() if c >= 3)
        avg_bri = min(100, max_same_block * 20)
        return {
            "status": "OK",
            "avg_bri": avg_bri,
            "high_clusters": high_clusters,
            "risky_supply_pct": 0,
            "same_block_buys": max_same_block,
            "unique_recipients": len(recipients),
            "detail": (f"{len(logs)} early swaps, max {max_same_block} in one "
                       f"block, {len(recipients)} distinct recipients."),
        }

    def deployer_history(self, address: str) -> Dict[str, Any]:
        token = self.validate_address(address)
        return self._deployer(self._rpc(), self._blockscout(), token, [])

    def _deployer(self, rpc: EthRpc, bs: Blockscout, token: str,
                  warnings: List[str]) -> Dict[str, Any]:
        deployer = None
        tx_hash = None
        block_number = None
        sc = bs.smart_contract(token) or {}
        if isinstance(sc, dict):
            ca = sc.get("creator_address_hash") or sc.get("creator_address")
            if isinstance(ca, dict):
                ca = ca.get("hash")
            deployer = ca
            tx_hash = sc.get("creation_tx_hash")
        if not deployer:
            legacy = bs.contract_creation(token) or {}
            result = legacy.get("result") if isinstance(legacy, dict) else None
            if isinstance(result, list) and result:
                deployer = result[0].get("contractCreator")
                tx_hash = result[0].get("txHash")
        # Prior deployments: count contract-creation txs (to == null) by deployer.
        prior = 0
        if deployer:
            txs = bs._get("/api", {"module": "account", "action": "txlist",
                                   "address": deployer, "sort": "asc"}) or {}
            rows = txs.get("result") if isinstance(txs, dict) else None
            if isinstance(rows, list):
                for r in rows:
                    to = (r.get("to") or "").strip()
                    created = r.get("contractAddress") or ""
                    if to == "" and created:
                        prior += 1
                        if block_number is None and created.lower() == token.lower():
                            try:
                                block_number = int(r.get("blockNumber"))
                            except (TypeError, ValueError):
                                pass
        # Exclude this token's own deployment from the "prior" count.
        prior_others = max(0, prior - 1) if prior else 0
        return {
            "deployer": deployer,
            "creation_tx": tx_hash,
            "block_number": block_number,
            "prior_deployments": prior_others,
            "history": {"contract_creations": prior},
        }

    def wash_trade(self, address: str) -> Dict[str, Any]:
        token = self.validate_address(address)
        rpc = self._rpc()
        pair = self._find_v2_pair(rpc, token)
        return self._wash(rpc, pair, [])

    def _wash(self, rpc: EthRpc, pair: Optional[str],
              warnings: List[str]) -> Dict[str, Any]:
        if not pair:
            return {"ok": False, "skipped_reason": "no_pair"}
        latest = rpc.eth_block_number()
        if latest <= 0:
            return {"ok": False, "skipped_reason": "no_block_number"}
        from_block = max(0, latest - 5000)
        logs = rpc.eth_get_logs(pair, [ethrpc.TOPIC_V2_SWAP], from_block, latest)
        swaps = len(logs)
        if swaps < 10:
            return {"ok": False, "skipped_reason": f"too_few_swaps ({swaps})"}
        signers = set()
        for lg in logs:
            topics = lg.get("topics") or []
            if len(topics) >= 3:
                signers.add(ethrpc.dec_address(topics[2]))
        unique = len(signers)
        ratio = unique / swaps if swaps else 0.0
        # Low unique/volume ratio => circular / wash-like flow.
        if ratio >= 0.5:
            band, score = "organic", int((1 - ratio) * 100)
        elif ratio >= 0.25:
            band, score = "suspicious", int((1 - ratio) * 100)
        else:
            band, score = "likely_wash", int((1 - ratio) * 100)
        return {
            "ok": True,
            "band": band,
            "score": score,
            "confidence": "medium",
            "sample": {"swaps_inspected": swaps, "unique_signers": unique},
        }

    # =====================================================================
    # Full scan — assembles the normalized report and scores it.
    # =====================================================================
    def scan(self, address: str, include_bundles: bool = False,
             **kwargs: Any) -> Dict[str, Any]:
        token = self.validate_address(address)
        cached = cache.get(self.chain, token, ttl=SCAN_CACHE_TTL)
        if cached is not None:
            cached["cached"] = True
            return cached

        from core.scoring import compute_risk

        rpc = self._rpc()
        bs = self._blockscout()
        warnings: List[str] = []
        report: Dict[str, Any] = {
            "chain": self.chain, "address": token, "token": token,
            "warnings": warnings,
        }

        meta = self._token_meta(rpc, bs, token, warnings)
        report["token_meta"] = meta
        supply = meta.get("supply_raw") or 0

        is_official = self.is_official_rwa(token)
        impersonation = (not is_official) and self._symbol_is_ticker(meta.get("symbol"))

        own = self._ownership(rpc, token, warnings)
        # Relax upgradeable/owner penalties for official custodied RWA tokens.
        mint_authority = None
        freeze_authority = None
        if not is_official:
            if own.get("mint_callable") and not own.get("owner_renounced"):
                mint_authority = own.get("owner") or "unknown-owner"
            if own.get("upgradeable_proxy"):
                freeze_authority = own.get("proxy_admin") or "upgradeable-proxy"
        report["mint_info"] = {
            "mint_authority": mint_authority,
            "freeze_authority": freeze_authority,
            "supply": supply,
        }
        # EVM ERC20s have no Solana-style mutable-metadata concept; leave the
        # metadata check "unknown" (weight 0) rather than fake a pass/fail.
        report["metadata"] = {}

        weth = self._weth(rpc)
        pair = self._find_v2_pair(rpc, token)
        dep = self._deployer(rpc, bs, token, warnings)
        report["deployer"] = {"deployer": dep.get("deployer")}
        report["deployer_history"] = {
            "initialize_mint_in_sample": dep.get("prior_deployments") or 0,
        }

        hres = self._holders(bs, token, supply, pair, dep.get("deployer"), 20, warnings)
        report["holders"] = hres["holders"]

        liq = self._liquidity(rpc, token, weth, warnings)
        report["dexscreener"] = {
            "total_liquidity_usd": liq.get("liquidity_usd") or 0,
            "pairs": [], "total_volume_24h": 0,
        }
        report["lp_burn"] = liq.get("lp_burn") or {"available": False}
        report["liquidity_detail"] = liq

        top_holder = None
        for h in hres["holders"]:
            if not h.get("is_lp") and not h.get("is_insider"):
                top_holder = h.get("address")
                break
        report["honeypot"] = self._honeypot(rpc, token, weth, pair, top_holder, warnings)

        report["volume_authenticity"] = self._wash(rpc, pair, warnings)

        if include_bundles:
            report["bundles"] = self._bundles(rpc, pair, dep.get("block_number"),
                                              supply, warnings)
        else:
            report["bundles"] = None

        # Risk modifiers — RWA impersonation is the heaviest signal here.
        modifiers: Dict[str, Any] = {}
        if impersonation:
            modifiers["rwa_impersonation"] = {
                "penalty": 45,
                "band": "FAIL",
                "detail": (f"Token symbol '{meta.get('symbol')}' impersonates a "
                           f"known stock ticker but is NOT an official Robinhood "
                           f"tokenized-stock contract."),
            }
        report["risk_modifiers"] = modifiers

        # Surface the EVM/RWA signals for API consumers (informational).
        report["evm_signals"] = {
            "is_official_rwa": is_official,
            "rwa_impersonation": impersonation,
            "owner": own.get("owner"),
            "owner_renounced": own.get("owner_renounced"),
            "upgradeable_proxy": own.get("upgradeable_proxy"),
            "mint_callable": own.get("mint_callable"),
        }

        report["risk"] = compute_risk(report)
        try:
            cache.set(self.chain, token, report)
        except Exception:  # noqa: BLE001
            pass
        return report


# ---------------------------------------------------------------------------
# Concrete per-chain adapters (registered).
# ---------------------------------------------------------------------------
@register
class RobinhoodAdapter(_BaseEVMAdapter):
    chain = "robinhood"
    display_name = "Robinhood Chain"


@register
class EthereumAdapter(_BaseEVMAdapter):
    chain = "eth"
    display_name = "Ethereum"


@register
class BaseChainAdapter(_BaseEVMAdapter):
    chain = "base"
    display_name = "Base"


@register
class BscAdapter(_BaseEVMAdapter):
    chain = "bsc"
    display_name = "BNB Smart Chain"
