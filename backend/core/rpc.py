"""Minimal EVM JSON-RPC + Blockscout transport (chain-agnostic).

Phase 2 note: added for the EVM adapters (starting with Robinhood Chain). It is
deliberately dependency-free beyond ``requests`` (already installed) — no
web3.py / eth-account. It provides:

  * :class:`EthRpc` — a single-endpoint JSON-RPC client with a per-provider
    rate-limit/retry queue that mirrors ``core.dexscreener._get_json`` (min
    inter-request spacing + exponential backoff on 429/5xx). Exposes
    ``eth_call`` / ``eth_get_storage_at`` / ``eth_get_code`` / ``eth_get_logs``
    (auto-paged in Alchemy-safe block chunks) / ``eth_block_number`` and a
    batched ``call_batch``.
  * :class:`Blockscout` — a thin GET wrapper over a Blockscout REST base with
    the same retry queue (free tier, optional API key).
  * A tiny hand-rolled ABI codec (``enc_*`` / ``dec_*``) plus the well-known
    ERC20 / Uniswap function *selectors* and event *topics* as constants.

Why hardcoded selectors/topics instead of computing them? Ethereum uses the
original Keccak-256, which the stdlib ``hashlib`` does not implement
(``sha3_256`` is the incompatible NIST finalized variant). Rather than add a
keccak dependency we pin the handful of 4-byte selectors and 32-byte event
topics we need; they are protocol constants and never change.
"""
from __future__ import annotations

import logging
import os
import threading
import time
from typing import Any, Dict, List, Optional, Sequence, Tuple, Union

import requests

log = logging.getLogger("rugscan.rpc")

HTTP_TIMEOUT = 30.0
# Alchemy caps eth_getLogs to a 500-block range on many tiers; stay well under.
DEFAULT_LOG_CHUNK = int(os.environ.get("EVM_LOG_CHUNK", "450"))
# Absolute ceiling on chunks paged for a single eth_getLogs sweep, so a wide
# range can't fan out into thousands of requests.
MAX_LOG_CHUNKS = int(os.environ.get("EVM_MAX_LOG_CHUNKS", "40"))

# ---------------------------------------------------------------------------
# ERC20 / Uniswap selectors (first 4 bytes of keccak(signature)) — constants.
# ---------------------------------------------------------------------------
SEL_NAME = "0x06fdde03"                       # name()
SEL_SYMBOL = "0x95d89b41"                      # symbol()
SEL_DECIMALS = "0x313ce567"                    # decimals()
SEL_TOTAL_SUPPLY = "0x18160ddd"                # totalSupply()
SEL_BALANCE_OF = "0x70a08231"                  # balanceOf(address)
SEL_OWNER = "0x8da5cb5b"                        # owner()
SEL_GET_OWNER = "0x893d20e8"                    # getOwner()  (BSC style)
SEL_WETH = "0xad5c4648"                         # WETH()
SEL_GET_PAIR = "0xe6a43905"                     # getPair(address,address)
SEL_GET_POOL = "0x1698ee82"                     # getPool(address,address,uint24)
SEL_GET_RESERVES = "0x0902f1ac"                 # getReserves()
SEL_TOKEN0 = "0x0dfe1681"                       # token0()
SEL_TOKEN1 = "0xd21220a7"                       # token1()
SEL_GET_AMOUNTS_OUT = "0xd06ca61f"              # getAmountsOut(uint256,address[])
SEL_TRANSFER = "0xa9059cbb"                     # transfer(address,uint256)
SEL_SWAP_EXACT_ETH = "0x7ff36ab5"              # swapExactETHForTokens(uint256,address[],address,uint256)

# mint(...) selectors we scan for in bytecode as a mintability heuristic.
MINT_SELECTORS = {
    "40c10f19",  # mint(address,uint256)
    "a0712d68",  # mint(uint256)
    "1249c58b",  # mint()
    "6a627842",  # mint(address)
}

# ---------------------------------------------------------------------------
# Event topics (keccak of the event signature) — constants.
# ---------------------------------------------------------------------------
TOPIC_TRANSFER = "0xddf252ad1be2c89b69c2b068fc378daa952ba7f163c4a11628f55a4df523b3ef"
TOPIC_V2_SWAP = "0xd78ad95fa46c994b6551d0da85fc275fe613ce37657fb8d5e3d130840159d822"
TOPIC_V2_PAIR_CREATED = "0x0d3648bd0f6ba80134a33ba9275ac585d9d315f0ad8355cddefde31afa28d0e9"
TOPIC_V3_SWAP = "0xc42079f94a6350d7e6235f29174924f928cc2ac818eb64fed8004e115fbcca67"

ZERO_ADDRESS = "0x0000000000000000000000000000000000000000"
DEAD_ADDRESS = "0x000000000000000000000000000000000000dead"

# EIP-1967 storage slots.
EIP1967_ADMIN_SLOT = "0x360894a13ba1a3210667c828492db98dca4e2076115d2eb2d4e23c8b8a7e7c40"
EIP1967_IMPL_SLOT = "0x360894a13ba1a3210667c828492db98dca4e2076115d2eb2d4e23c8b8a7e7c3f"


# ---------------------------------------------------------------------------
# ABI codec (subset). All hex in/out is lower-case, "0x"-prefixed.
# ---------------------------------------------------------------------------
def _strip0x(h: str) -> str:
    h = (h or "").strip()
    return h[2:] if h.lower().startswith("0x") else h


def enc_uint(n: int) -> str:
    return f"{int(n) & (2**256 - 1):064x}"


def enc_address(addr: str) -> str:
    a = _strip0x(addr).lower().rjust(40, "0")[-40:]
    return a.rjust(64, "0")


def enc_call(selector: str, *words: str) -> str:
    """selector + concatenated 32-byte words (already hex, no 0x)."""
    return selector + "".join(words)


def enc_address_array(addrs: Sequence[str], head_offset_words: int) -> Tuple[str, str]:
    """Encode a dynamic address[] argument.

    Returns ``(head, tail)`` where ``head`` is the 32-byte offset word and
    ``tail`` is the length-prefixed element block. ``head_offset_words`` is the
    number of 32-byte words that precede the tail in the full arg region.
    """
    head = enc_uint(head_offset_words * 32)
    tail = enc_uint(len(addrs)) + "".join(enc_address(a) for a in addrs)
    return head, tail


def dec_uint(data: str) -> int:
    d = _strip0x(data)
    if not d:
        return 0
    return int(d[:64] or "0", 16)


def dec_address(data: str) -> str:
    d = _strip0x(data).rjust(64, "0")
    return "0x" + d[-40:]


def dec_uint_array(data: str) -> List[int]:
    """Decode ``uint256[]`` return data (offset, length, elements)."""
    d = _strip0x(data)
    if len(d) < 128:
        return []
    # word0 = offset (usually 0x20); read length at that offset.
    off = int(d[0:64], 16) * 2
    if len(d) < off + 64:
        return []
    length = int(d[off:off + 64], 16)
    out: List[int] = []
    cur = off + 64
    for _ in range(length):
        if len(d) < cur + 64:
            break
        out.append(int(d[cur:cur + 64], 16))
        cur += 64
    return out


def dec_string(data: str) -> Optional[str]:
    """Decode an ABI string return, tolerating the legacy bytes32 form."""
    d = _strip0x(data)
    if not d:
        return None
    # Dynamic string: offset (0x20), length, bytes.
    try:
        if len(d) >= 128 and int(d[0:64], 16) == 0x20:
            length = int(d[64:128], 16)
            raw = d[128:128 + length * 2]
            return bytes.fromhex(raw).decode("utf-8", "replace").strip("\x00") or None
    except Exception:
        pass
    # Legacy bytes32 (name/symbol packed, right-padded with zeros).
    try:
        raw = bytes.fromhex(d[:64])
        return raw.rstrip(b"\x00").decode("utf-8", "replace").strip("\x00") or None
    except Exception:
        return None


def dec_reserves(data: str) -> Tuple[int, int, int]:
    """Decode UniswapV2 getReserves() -> (reserve0, reserve1, blockTimestampLast)."""
    d = _strip0x(data).rjust(192, "0")
    r0 = int(d[0:64], 16)
    r1 = int(d[64:128], 16)
    ts = int(d[128:192], 16)
    return r0, r1, ts


# ---------------------------------------------------------------------------
# Rate-limit / retry queue (mirrors core.dexscreener._get_json semantics).
# ---------------------------------------------------------------------------
class _RateLimiter:
    """Per-provider min-interval throttle. Thread-safe."""

    def __init__(self, min_interval: float):
        self.min_interval = max(0.0, min_interval)
        self._lock = threading.Lock()
        self._last = 0.0

    def wait(self) -> None:
        if self.min_interval <= 0:
            return
        with self._lock:
            now = time.monotonic()
            delta = now - self._last
            if delta < self.min_interval:
                time.sleep(self.min_interval - delta)
            self._last = time.monotonic()


class EthRpc:
    """Single-endpoint EVM JSON-RPC client with a rate-limit/retry queue."""

    def __init__(self, url: str, min_interval: float = 0.0,
                 max_attempts: int = 4, session: Optional[requests.Session] = None):
        self.url = url
        self._limiter = _RateLimiter(min_interval)
        self.max_attempts = max_attempts
        self._session = session or requests.Session()
        self._id = 0

    # -- transport chokepoint (monkeypatched in tests) ----------------------
    def _post(self, payload: Union[dict, list]) -> Any:
        """POST a JSON-RPC payload and return the parsed JSON body.

        Retries on 429/5xx and transient network errors with backoff. Raises
        RuntimeError once attempts are exhausted.
        """
        last_err: Optional[Exception] = None
        for attempt in range(self.max_attempts):
            self._limiter.wait()
            try:
                r = self._session.post(
                    self.url, json=payload, timeout=HTTP_TIMEOUT,
                    headers={"Content-Type": "application/json"},
                )
            except requests.RequestException as e:
                last_err = e
                time.sleep(0.6 + 0.5 * attempt)
                continue
            if r.status_code in (429, 500, 502, 503, 504):
                last_err = RuntimeError(f"rpc http {r.status_code}")
                time.sleep(1.5 * (attempt + 1))
                continue
            if r.status_code >= 400:
                raise RuntimeError(f"rpc http {r.status_code}: {r.text[:200]}")
            return r.json()
        raise RuntimeError(f"rpc post failed after {self.max_attempts} attempts: {last_err}")

    # -- core call ----------------------------------------------------------
    def call(self, method: str, params: Optional[list] = None) -> Any:
        self._id += 1
        payload = {"jsonrpc": "2.0", "id": self._id, "method": method,
                   "params": params or []}
        data = self._post(payload)
        if isinstance(data, dict) and data.get("error"):
            raise RpcError(method, data["error"])
        return (data or {}).get("result") if isinstance(data, dict) else None

    def call_soft(self, method: str, params: Optional[list] = None,
                  default: Any = None) -> Any:
        """Like :meth:`call` but never raises — returns ``default`` on error.

        Reverts (a common, expected outcome for honeypot sims) come back as an
        RpcError; callers that only care *whether* a call reverted use this.
        """
        try:
            return self.call(method, params)
        except Exception as e:  # noqa: BLE001 - fail-soft by design
            log.debug("rpc call_soft %s failed: %s", method, e)
            return default

    def call_batch(self, calls: List[Tuple[str, list]]) -> List[Any]:
        """Batched JSON-RPC. Returns results in request order; failed entries
        come back as ``None`` (fail-soft so one bad sub-call can't sink the
        batch)."""
        if not calls:
            return []
        payload = []
        for i, (method, params) in enumerate(calls):
            payload.append({"jsonrpc": "2.0", "id": i, "method": method,
                            "params": params or []})
        data = self._post(payload)
        by_id: Dict[int, Any] = {}
        if isinstance(data, list):
            for item in data:
                if isinstance(item, dict):
                    by_id[item.get("id")] = None if item.get("error") else item.get("result")
        return [by_id.get(i) for i in range(len(calls))]

    # -- typed convenience helpers ------------------------------------------
    def eth_call(self, to: str, data: str, from_: Optional[str] = None,
                 value: Optional[int] = None, block: str = "latest",
                 soft: bool = False) -> Any:
        tx: Dict[str, Any] = {"to": to, "data": data if data.startswith("0x") else "0x" + data}
        if from_:
            tx["from"] = from_
        if value is not None:
            tx["value"] = hex(int(value))
        fn = self.call_soft if soft else self.call
        return fn("eth_call", [tx, block])

    def eth_get_storage_at(self, address: str, slot: str, block: str = "latest") -> Optional[str]:
        return self.call_soft("eth_getStorageAt", [address, slot, block])

    def eth_get_code(self, address: str, block: str = "latest") -> str:
        return self.call_soft("eth_getCode", [address, block], default="0x") or "0x"

    def eth_block_number(self) -> int:
        res = self.call_soft("eth_blockNumber", [])
        try:
            return int(res, 16)
        except (TypeError, ValueError):
            return 0

    def eth_get_logs(self, address: Optional[str], topics: Optional[list],
                     from_block: int, to_block: int,
                     chunk: int = DEFAULT_LOG_CHUNK,
                     max_chunks: int = MAX_LOG_CHUNKS) -> List[Dict[str, Any]]:
        """Paged eth_getLogs across [from_block, to_block] in <= chunk ranges."""
        if to_block < from_block:
            return []
        out: List[Dict[str, Any]] = []
        start = from_block
        chunks = 0
        while start <= to_block and chunks < max_chunks:
            end = min(start + chunk - 1, to_block)
            flt: Dict[str, Any] = {"fromBlock": hex(start), "toBlock": hex(end)}
            if address:
                flt["address"] = address
            if topics:
                flt["topics"] = topics
            res = self.call_soft("eth_getLogs", [flt], default=None)
            if isinstance(res, list):
                out.extend(res)
            start = end + 1
            chunks += 1
        return out


class RpcError(RuntimeError):
    """A JSON-RPC ``error`` object (includes reverts)."""

    def __init__(self, method: str, error: Any):
        self.method = method
        self.error = error
        msg = error.get("message") if isinstance(error, dict) else str(error)
        super().__init__(f"RPC error for {method}: {msg}")


# ---------------------------------------------------------------------------
# Blockscout REST wrapper (free API, optional key).
# ---------------------------------------------------------------------------
class Blockscout:
    """Thin GET wrapper over a Blockscout REST base with a retry queue."""

    def __init__(self, base: str, api_key: Optional[str] = None,
                 min_interval: float = 0.2, max_attempts: int = 3,
                 session: Optional[requests.Session] = None):
        self.base = base.rstrip("/")
        self.api_key = api_key
        self._limiter = _RateLimiter(min_interval)
        self.max_attempts = max_attempts
        self._session = session or requests.Session()

    def _get(self, path: str, params: Optional[dict] = None) -> Optional[Any]:
        params = dict(params or {})
        if self.api_key:
            params.setdefault("apikey", self.api_key)
        url = f"{self.base}{path}"
        last_err: Optional[Exception] = None
        for attempt in range(self.max_attempts):
            self._limiter.wait()
            try:
                r = self._session.get(
                    url, params=params, timeout=HTTP_TIMEOUT,
                    headers={"Accept": "application/json"},
                )
            except requests.RequestException as e:
                last_err = e
                time.sleep(0.6 + 0.5 * attempt)
                continue
            if r.status_code == 404:
                return None
            if r.status_code == 429:
                time.sleep(1.5 * (attempt + 1))
                continue
            if r.status_code >= 400:
                return None
            try:
                return r.json()
            except ValueError:
                return None
        log.debug("blockscout GET %s failed: %s", path, last_err)
        return None

    # v2 REST endpoints -----------------------------------------------------
    def token_holders(self, address: str) -> Optional[Any]:
        return self._get(f"/api/v2/tokens/{address}/holders")

    def token_info(self, address: str) -> Optional[Any]:
        return self._get(f"/api/v2/tokens/{address}")

    def smart_contract(self, address: str) -> Optional[Any]:
        return self._get(f"/api/v2/smart-contracts/{address}")

    def address_counters(self, address: str) -> Optional[Any]:
        return self._get(f"/api/v2/addresses/{address}/counters")

    # legacy ?module= endpoints --------------------------------------------
    def contract_creation(self, address: str) -> Optional[Any]:
        return self._get("/api", {
            "module": "contract", "action": "getcontractcreation",
            "contractaddresses": address,
        })
