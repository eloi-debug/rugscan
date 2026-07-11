"""Solana token risk scanner — orchestrates RPC + DexScreener + Jupiter
and computes a 0–100 safety score.

This module is the production-grade twin of /app/test_core.py (the POC).
"""
from __future__ import annotations

import base64
import json
import logging
import os
import time
from typing import Any, Dict, List, Optional, Tuple

import base58
import httpx

log = logging.getLogger("rugscan.scanner")

# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------
_DEFAULT_HELIUS = os.environ.get("HELIUS_API_KEY")
_HELIUS_URL = (
    f"https://mainnet.helius-rpc.com/?api-key={_DEFAULT_HELIUS}"
    if _DEFAULT_HELIUS
    else ""
)
_DEFAULT_ENDPOINTS = [
    os.environ.get("SOLANA_RPC_URL") or "",
    _HELIUS_URL,
    "https://api.mainnet-beta.solana.com",
    "https://solana-rpc.publicnode.com",
]
RPC_ENDPOINTS: List[str] = [u for u in _DEFAULT_ENDPOINTS if u]
# DexScreener / Jupiter market-data config + helpers were moved to
# ``core.dexscreener`` in the Phase 1 multi-chain refactor. They're re-imported
# below so ``scanner.DEXSCREENER_BASE`` / ``scanner.fetch_dexscreener`` etc.
# stay available to existing callers.
from core.dexscreener import (  # noqa: E402
    DEXSCREENER_BASE,
    JUPITER_V2_SEARCH,
    _get_json,
    fetch_dexscreener,
    fetch_jupiter,
)
TOKEN_METADATA_PROGRAM_ID = "metaqbxxUerdq28cj1RbAWkYQm3ybzjb6a8bt518x1s"
KNOWN_BURN_ADDRESSES = {
    "1nc1nerator11111111111111111111111111111111",
    "11111111111111111111111111111111",
    "deaddeaddeaddeaddeaddeaddeaddeaddeaddead",
    "burnBurnBurnBurnBurnBurnBurnBurnBurnBurn1",
}
LP_PROGRAM_OWNERS = {
    "675kPX9MHTjS2zt1qfr1NYHuzeLXfQM9H24wFSUt1Mp8",  # Raydium AMM v4
    "CAMMCzo5YL8w4VFF8KVHrK22GGUsp5VTaW7grrKgrWqK",  # Raydium CLMM
    "whirLbMiicVdio4qvUfM5KAg6Ct8VwpYzGff3uctyCc",  # Orca Whirlpools
    "Eo7WjKq67rjJQSZxS6z3YkapzY3eMj6Xy8X5EQVn5UaB",  # Meteora
}
KNOWN_LOCKER_ADDRESSES = {
    "strmRqUCoQUgGUan5YhzUZa6KqdzwX5L6FpUxfmKg5m": "Streamflow",
    "LockrWmn6K5twhz3y9wM9yaB4veZy4A8YBejDM6GVdN": "RaydiumCPMM",
}
RAYDIUM_V4_PROGRAM = "675kPX9MHTjS2zt1qfr1NYHuzeLXfQM9H24wFSUt1Mp8"
_RAYDIUM_V4_LP_MINT_OFFSET = 496
HTTP_TIMEOUT = 30.0
MAX_RPC_ATTEMPTS = 4
# Inline /api/scan/bundles wallet cap (F15). The standalone /api/bundles
# fast path keeps the looser default cap (50) since its latency budget is
# wider; the inline path trims to the top 25 holders, which carry the
# coordination signal, to fit solscanner's ~15-20s budget.
INLINE_BUNDLE_WALLET_CAP = int(os.environ.get("INLINE_BUNDLE_WALLET_CAP", "25"))

# ---------------------------------------------------------------------------
# RPC core
# ---------------------------------------------------------------------------
def _is_rate_limit(err: Any) -> bool:
    if not isinstance(err, dict):
        return False
    code = err.get("code")
    msg = (err.get("message") or "").lower()
    return code == 429 or "too many" in msg or "rate" in msg or "overloaded" in msg

def _is_blocked(err: Any) -> bool:
    if not isinstance(err, dict):
        return False
    msg = (err.get("message") or "").lower()
    return (
        "blocked" in msg or "not available" in msg or "upgrade" in msg
        or "not allowed" in msg or "too many accounts" in msg
    )

def _cache_key(method: str, params: list) -> str:
    """Stable string key for a (method, params) RPC pair."""
    try:
        return method + ":" + json.dumps(params, sort_keys=True, default=str)
    except Exception:
        return method + ":" + repr(params)


def _post_rpc(client: httpx.Client, method: str, params: list,
              cache: Optional[Dict[str, Any]] = None) -> Any:
    # Request-scoped de-dupe: identical (method, params) within one scan are
    # served from the cache instead of re-hitting the provider (F2/F14). The
    # cache is a plain dict owned by the caller and lives only for the scan.
    ck: Optional[str] = None
    if cache is not None:
        ck = _cache_key(method, params)
        if ck in cache:
            return cache[ck]
    last_err: Optional[Exception] = None
    body = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params}
    for endpoint in RPC_ENDPOINTS:
        for attempt in range(MAX_RPC_ATTEMPTS):
            try:
                r = client.post(endpoint, json=body, timeout=HTTP_TIMEOUT,
                                headers={"Content-Type": "application/json"})
                if r.status_code in (429, 503):
                    last_err = RuntimeError(f"{endpoint} http {r.status_code} for {method}")
                    time.sleep(1.5 + 1.0 * attempt)
                    continue
                if r.status_code in (401, 403):
                    # Endpoint rejects us — no retry helps; try the next one.
                    last_err = RuntimeError(f"{endpoint} http {r.status_code} for {method}")
                    break
                r.raise_for_status()
                data = r.json()
                if "error" in data:
                    err = data["error"]
                    if _is_blocked(err):
                        last_err = RuntimeError(f"{endpoint} blocks {method}: {err}")
                        break
                    if _is_rate_limit(err):
                        last_err = RuntimeError(f"rate-limited {endpoint}: {err}")
                        time.sleep(1.0 + 1.0 * attempt)
                        continue
                    raise RuntimeError(f"RPC error {method} via {endpoint}: {err}")
                result = data["result"]
                if ck is not None and cache is not None:
                    cache[ck] = result
                return result
            except httpx.HTTPError as e:
                last_err = e
                time.sleep(0.6 + 0.5 * attempt)
                continue
        # Inner loop exhausted (timeout / 429 / 401-403 / blocked) — fall
        # through to the next endpoint instead of failing the whole scan.
    raise RuntimeError(f"All RPC endpoints failed for {method}: {last_err}")


class SharedRpc:
    """Per-scan RPC handle (F2/F14): one shared httpx.Client with the
    failover-correct `_post_rpc` plus a request-scoped result cache so the
    scanner and every sub-analyzer (honeypot / volume_authenticity /
    bundle_detector) de-dupe identical calls within a single scan instead of
    each rolling its own single-endpoint client.

    The cache lives only for the lifetime of this object. It is safe to share
    the underlying httpx.Client across threads (httpx.Client is thread-safe
    for concurrent requests); the cache dict's get/set are atomic enough for
    our read-mostly de-dupe use under the bounded thread pool.
    """

    __slots__ = ("client", "cache")

    def __init__(self, client: httpx.Client,
                 cache: Optional[Dict[str, Any]] = None) -> None:
        self.client = client
        self.cache = cache if cache is not None else {}

    def call(self, method: str, params: list) -> Any:
        return _post_rpc(self.client, method, params, cache=self.cache)


# ---------------------------------------------------------------------------
# Metaplex metadata
# ---------------------------------------------------------------------------
def derive_metadata_pda(mint_b58: str) -> str:
    from solders.pubkey import Pubkey  # type: ignore

    program = Pubkey.from_string(TOKEN_METADATA_PROGRAM_ID)
    mint = Pubkey.from_string(mint_b58)
    pda, _ = Pubkey.find_program_address(
        [b"metadata", bytes(program), bytes(mint)], program)
    return str(pda)

def _read_string(buf: bytes, off: int) -> Tuple[str, int]:
    if off + 4 > len(buf):
        raise ValueError("string len out of bounds")
    n = int.from_bytes(buf[off:off + 4], "little")
    off += 4
    if n > 1024 or off + n > len(buf):
        raise ValueError(f"string too long n={n}")
    s = buf[off:off + n].decode("utf-8", errors="replace").rstrip("\x00")
    return s, off + n

def parse_metaplex_metadata(data: bytes) -> Dict[str, Any]:
    out: Dict[str, Any] = {"raw_size": len(data)}
    off = 0
    out["key"] = data[off]; off += 1
    out["update_authority"] = base58.b58encode(data[off:off + 32]).decode(); off += 32
    out["mint"] = base58.b58encode(data[off:off + 32]).decode(); off += 32
    name, off = _read_string(data, off)
    symbol, off = _read_string(data, off)
    uri, off = _read_string(data, off)
    out["name"] = name.strip()
    out["symbol"] = symbol.strip()
    out["uri"] = uri.strip()
    out["seller_fee_basis_points"] = int.from_bytes(data[off:off + 2], "little")
    off += 2
    has_creators = data[off]; off += 1
    out["has_creators"] = bool(has_creators)
    if has_creators == 1:
        n_creators = int.from_bytes(data[off:off + 4], "little"); off += 4
        if n_creators > 10:
            raise ValueError(f"creators count unrealistic: {n_creators}")
        for _ in range(n_creators):
            off += 32 + 1 + 1
    out["primary_sale_happened"] = bool(data[off]); off += 1
    out["is_mutable"] = bool(data[off]); off += 1
    return out

# ---------------------------------------------------------------------------
# Fetchers
# ---------------------------------------------------------------------------
def fetch_mint_info(client: httpx.Client, mint: str,
                    cache: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    res = _post_rpc(client, "getAccountInfo", [mint, {"encoding": "jsonParsed"}], cache=cache)
    if not res or not res.get("value"):
        raise RuntimeError("Mint account not found")
    val = res["value"]
    parsed = (val.get("data") or {}).get("parsed", {}) if isinstance(
        val.get("data"), dict) else {}
    info = parsed.get("info", {}) if parsed else {}
    return {
        "owner_program": val.get("owner"),
        "mint_authority": info.get("mintAuthority"),
        "freeze_authority": info.get("freezeAuthority"),
        "decimals": info.get("decimals"),
        "supply": info.get("supply"),
        "is_initialized": info.get("isInitialized"),
        "extensions": info.get("extensions"),
    }

def fetch_token_supply(client: httpx.Client, mint: str,
                       cache: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    res = _post_rpc(client, "getTokenSupply", [mint], cache=cache)
    return res.get("value", {}) if res else {}

def fetch_largest_accounts(client: httpx.Client, mint: str, limit: int = 20,
                           cache: Optional[Dict[str, Any]] = None) -> List[Dict[str, Any]]:
    try:
        res = _post_rpc(client, "getTokenLargestAccounts", [mint], cache=cache)
    except Exception as e:
        msg = str(e).lower()
        if ("too many" in msg or "overloaded" in msg or "timeout" in msg
                or "timed out" in msg or "blocks" in msg):
            log.warning("getTokenLargestAccounts soft-failed for %s: %s", mint, e)
            return []
        raise
    accs = (res or {}).get("value", []) or []
    return accs[:limit]

def fetch_owners_for_token_accounts(
    client: httpx.Client, addrs: List[str],
    cache: Optional[Dict[str, Any]] = None) -> Dict[str, str]:
    if not addrs:
        return {}
    res = _post_rpc(client, "getMultipleAccounts", [addrs, {"encoding": "jsonParsed"}], cache=cache)
    out: Dict[str, str] = {}
    values = (res or {}).get("value", []) or []
    for addr, val in zip(addrs, values):
        owner = ""
        if val and isinstance(val.get("data"), dict):
            owner = val["data"].get("parsed", {}).get("info", {}).get("owner") or ""
        out[addr] = owner
    return out

def fetch_metadata(client: httpx.Client, mint: str,
                   cache: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    pda = derive_metadata_pda(mint)
    res = _post_rpc(client, "getAccountInfo", [pda, {"encoding": "base64"}], cache=cache)
    if not res or not res.get("value"):
        return {"pda": pda, "exists": False}
    data_field = res["value"].get("data")
    if not data_field or not isinstance(data_field, list):
        return {"pda": pda, "exists": False}
    raw = base64.b64decode(data_field[0])
    try:
        parsed = parse_metaplex_metadata(raw)
        parsed["pda"] = pda
        parsed["exists"] = True
        return parsed
    except Exception as e:
        return {"pda": pda, "exists": True, "parse_error": str(e), "raw_size": len(raw)}

def fetch_deployer(client: httpx.Client, mint: str,
                   cache: Optional[Dict[str, Any]] = None) -> Optional[Dict[str, Any]]:
    before: Optional[str] = None
    oldest_sig: Optional[str] = None
    oldest_block_time: Optional[int] = None
    iters = 0
    while True:
        params: List[Any] = [mint, {"limit": 1000}]
        if before:
            params[1]["before"] = before
        try:
            sigs = _post_rpc(client, "getSignaturesForAddress", params, cache=cache) or []
        except Exception:
            break
        if not sigs:
            break
        last = sigs[-1]
        oldest_sig = last["signature"]
        oldest_block_time = last.get("blockTime")
        if len(sigs) < 1000:
            break
        before = oldest_sig
        iters += 1
        if iters > 6:
            break
    if not oldest_sig:
        return None
    try:
        tx = _post_rpc(
            client, "getTransaction",
            [oldest_sig, {"encoding": "jsonParsed", "maxSupportedTransactionVersion": 0}],
            cache=cache)
    except Exception:
        return {"deployer": None, "first_signature": oldest_sig, "block_time": oldest_block_time}
    if not isinstance(tx, dict):
        return {"deployer": None, "first_signature": oldest_sig, "block_time": oldest_block_time}
    transaction = tx.get("transaction")
    msg = transaction.get("message") if isinstance(transaction, dict) else None
    keys = (msg.get("accountKeys") if isinstance(msg, dict) else None) or []
    deployer: Optional[str] = None
    for k in keys:
        if isinstance(k, dict):
            if k.get("signer"):
                deployer = k.get("pubkey")
                break
        else:
            deployer = k
            break
    if not deployer and keys:
        first = keys[0]
        deployer = first.get("pubkey") if isinstance(first, dict) else first
    return {
        "deployer": deployer,
        "first_signature": oldest_sig,
        "block_time": oldest_block_time,
        "slot": tx.get("slot"),
    }

def fetch_deployer_history(client: httpx.Client, deployer: str, max_check: int = 50,
                           cache: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    if not deployer:
        return {"checked": 0}
    try:
        sigs = _post_rpc(client, "getSignaturesForAddress", [deployer, {"limit": max_check}], cache=cache) or []
    except Exception:
        return {"checked": 0}
    sample = sigs[:5]
    initialize_hits = 0
    for s in sample:
        sig = s.get("signature") if isinstance(s, dict) else s
        if not isinstance(sig, str):
            continue
        try:
            tx = _post_rpc(
                client, "getTransaction",
                [sig, {"encoding": "jsonParsed", "maxSupportedTransactionVersion": 0}],
                cache=cache)
        except Exception:
            continue
        if not isinstance(tx, dict):
            continue
        transaction = tx.get("transaction")
        message = transaction.get("message") if isinstance(transaction, dict) else None
        instructions = (message.get("instructions") if isinstance(message, dict) else None) or []
        for ix in instructions:
            parsed = ix.get("parsed") if isinstance(ix, dict) else None
            t = parsed.get("type") if isinstance(parsed, dict) else None
            if isinstance(t, str) and "InitializeMint" in t:
                initialize_hits += 1
                break
    return {"checked": len(sigs), "sampled": len(sample), "initialize_mint_in_sample": initialize_hits}

def _extract_lp_mint_raydium_v4(data: bytes) -> Optional[str]:
    """Extract LP mint pubkey from a Raydium V4 AMM pool account.
    The pool layout has lpMintAddress at offset 496 (32 bytes).
    """
    if len(data) < _RAYDIUM_V4_LP_MINT_OFFSET + 32:
        return None
    raw = data[_RAYDIUM_V4_LP_MINT_OFFSET : _RAYDIUM_V4_LP_MINT_OFFSET + 32]
    if not any(b):
        return None
    return base58.b58encode(raw).decode("ascii")

def fetch_lp_burn_data(client: httpx.Client, pairs: List[Dict[str, Any]],
                       cache: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Analyze LP burn/lock for token pairs from DexScreener.
    Returns a dict with burned_pct, locked_pct, unlocked_pct, locker, detail, available.
    """
    result: Dict[str, Any] = {
        "available": False, "burned_pct": 0.0, "locked_pct": 0.0,
        "unlocked_pct": 100.0, "locker": None, "detail": "",
    }
    if not pairs:
        return result
    raydium_pools = [p for p in pairs if p.get("dexId") == "raydium"]
    if not raydium_pools:
        return result
    pools_to_check = raydium_pools[:3]
    total_burned = 0.0
    total_locked = 0.0
    total_unlocked = 0.0
    total_supply = 0.0
    locker_found: Optional[str] = None
    for pool in pools_to_check:
        pair_addr = pool.get("pairAddress")
        if not pair_addr:
            continue
        try:
            res = _post_rpc(client, "getAccountInfo",
                            [pair_addr, {"encoding": "base64"}], cache=cache)
        except Exception:
            log.warning("Failed getAccountInfo for pool %s: skipping", pair_addr)
            continue
        val = (res or {}).get("value")
        if not val:
            continue
        owner = val.get("owner", "")
        if owner != RAYDIUM_V4_PROGRAM:
            log.debug("Pool %s not owned by Raydium V4 (%s); skipping", pair_addr, owner)
            continue
        data_field = val.get("data")
        if not data_field or not isinstance(data_field, list):
            continue
        try:
            raw = base64.b64decode(data_field[0])
        except Exception:
            continue
        lp_mint = _extract_lp_mint_raydium_v4(raw)
        if not lp_mint:
            continue
        try:
            supply_res = _post_rpc(client, "getTokenSupply", [lp_mint], cache=cache)
        except Exception:
            log.warning("getTokenSupply failed for LP mint %s", lp_mint)
            continue
        supply_val = (supply_res or {}).get("value")
        if not supply_val:
            continue
        try:
            pool_supply = float(supply_val.get("amount") or 0)
        except Exception:
            continue
        if pool_supply <= 0:
            continue
        try:
            largest_res = _post_rpc(client, "getTokenLargestAccounts", [lp_mint], cache=cache)
        except Exception:
            log.warning("getTokenLargestAccounts failed for LP mint %s", lp_mint)
            continue
        largest = (largest_res or {}).get("value", []) or []
        if not largest:
            continue
        holder_addrs = [h["address"] for h in largest]
        try:
            owners = fetch_owners_for_token_accounts(client, holder_addrs, cache=cache)
        except Exception:
            owners = {}
        for h in largest:
            addr = h.get("address", "")
            try:
                amt = float(h.get("amount") or 0)
            except Exception:
                continue
            owner = owners.get(addr, "")
            if addr in KNOWN_BURN_ADDRESSES:
                total_burned += amt
            elif owner in KNOWN_LOCKER_ADDRESSES:
                total_locked += amt
                if locker_found is None:
                    locker_found = KNOWN_LOCKER_ADDRESSES[owner]
            else:
                total_unlocked += amt
        total_supply = max(total_supply, pool_supply)
    if total_supply <= 0:
        return result
    burned_pct = (total_burned / total_supply) * 100.0
    locked_pct = (total_locked / total_supply) * 100.0
    unlocked_pct = (total_unlocked / total_supply) * 100.0
    result["available"] = True
    result["burned_pct"] = round(burned_pct, 1)
    result["locked_pct"] = round(locked_pct, 1)
    result["unlocked_pct"] = round(unlocked_pct, 1)
    result["locker"] = locker_found
    parts = []
    parts.append(f"{burned_pct:.1f}% burned")
    if locked_pct > 0:
        locker_str = f" ({locker_found})" if locker_found else ""
        parts.append(f"{locked_pct:.1f}% locked{locker_str}")
    if unlocked_pct > 0:
        parts.append(f"{unlocked_pct:.1f}% unlocked")
    result["detail"] = ", ".join(parts)
    return result

# ---------------------------------------------------------------------------
# Risk scoring
# ---------------------------------------------------------------------------
# The 0-100 scoring engine (RiskCheck, CHECK_FULL_WEIGHTS, compute_risk) was
# moved verbatim to ``core.scoring`` in the Phase 1 multi-chain refactor so it
# is chain-agnostic. It is re-imported here so ``scanner.compute_risk`` /
# ``scanner.RiskCheck`` stay importable for existing callers and tests.
from core.scoring import (  # noqa: E402
    CHECK_FULL_WEIGHTS,
    RiskCheck,
    compute_risk,
)


def _holder_label(owner: Optional[str], address: str) -> str:
    target = owner or address
    if not target:
        return "unknown"
    if (target in KNOWN_BURN_ADDRESSES or target.lower().startswith("dead")
            or target.startswith("1nc1nerator")):
        return "burn"
    if target in LP_PROGRAM_OWNERS or owner in LP_PROGRAM_OWNERS:
        return "liquidity_pool"
    return "wallet"

# ---------------------------------------------------------------------------
# Orchestrator
# ---------------------------------------------------------------------------
def _build_holders(
    client: httpx.Client,
    mint: str,
    mint_info: Optional[Dict[str, Any]],
    warnings: List[str],
    cache: Optional[Dict[str, Any]] = None,
) -> List[Dict[str, Any]]:
    """Fetch the largest token accounts and resolve their owners into the
    holder dicts used by scoring + bundle analysis. Shared by the full scan
    and the /api/bundles fast path so they can't drift."""
    holders_out: List[Dict[str, Any]] = []
    try:
        holders_raw = fetch_largest_accounts(client, mint, limit=20, cache=cache)
        owners: Dict[str, str] = {}
        if holders_raw:
            try:
                owners = fetch_owners_for_token_accounts(
                    client, [h["address"] for h in holders_raw], cache=cache)
            except Exception as e:
                warnings.append(f"holder_owners: {e}")
        decimals = (mint_info or {}).get("decimals") or 0
        try:
            supply_ui = float((mint_info or {}).get("supply") or 0)
        except Exception:
            supply_ui = 0.0
        for h in holders_raw:
            amount_raw = float(h.get("amount") or 0)
            pct = (amount_raw / supply_ui * 100.0) if supply_ui > 0 else 0.0
            addr = h.get("address")
            owner = owners.get(addr, "")
            holders_out.append({
                "address": addr,
                "amount": amount_raw,
                "ui_amount_string": h.get("uiAmountString"),
                "decimals": h.get("decimals", decimals),
                "owner": owner,
                "pct": round(pct, 4),
                "label": _holder_label(owner, addr),
            })
    except Exception as e:
        warnings.append(f"holders: {e}")
    return holders_out


def fetch_holders_only(mint: str) -> Dict[str, Any]:
    """Lightweight holders + supply fetch for the /api/bundles fast path (F12).

    Runs only the three RPC calls bundle analysis needs (mint info, largest
    accounts, owner resolution) — no honeypot, no 75-tx volume_authenticity,
    no deployer walk, no modifiers — and returns just {holders, mint_info,
    token_supply, warnings}.
    """
    warnings: List[str] = []
    with httpx.Client() as client:
        rpc = SharedRpc(client)
        mint_info: Optional[Dict[str, Any]] = None
        try:
            mint_info = fetch_mint_info(client, mint, cache=rpc.cache)
        except Exception as e:
            warnings.append(f"mint_info: {e}")
        holders = _build_holders(client, mint, mint_info, warnings, cache=rpc.cache)
        try:
            token_supply = float((mint_info or {}).get("supply") or 0)
        except Exception:
            token_supply = 0.0
    return {
        "holders": holders,
        "mint_info": mint_info,
        "token_supply": token_supply,
        "warnings": warnings,
    }


def scan_mint(mint: str, include_bundles: bool = False) -> Dict[str, Any]:
    warnings: List[str] = []
    out: Dict[str, Any] = {"mint": mint, "warnings": warnings}
    with httpx.Client() as client:
        # Per-scan shared RPC handle: one client + one result cache reused by
        # every fetcher and sub-analyzer so identical calls de-dupe (F2/F14).
        rpc = SharedRpc(client)
        cache = rpc.cache
        try:
            out["mint_info"] = fetch_mint_info(client, mint, cache=cache)
        except Exception as e:
            warnings.append(f"mint_info: {e}")
            out["mint_info"] = None
        try:
            out["token_supply"] = fetch_token_supply(client, mint, cache=cache)
        except Exception as e:
            warnings.append(f"token_supply: {e}")
        holders_out = _build_holders(client, mint, out.get("mint_info"), warnings, cache=cache)
        out["holders"] = holders_out
        try:
            out["metadata"] = fetch_metadata(client, mint, cache=cache)
        except Exception as e:
            warnings.append(f"metadata: {e}")
            out["metadata"] = None
        try:
            out["deployer"] = fetch_deployer(client, mint, cache=cache)
        except Exception as e:
            warnings.append(f"deployer: {e}")
            out["deployer"] = None
        try:
            depl = (out.get("deployer") or {}).get("deployer") if out.get("deployer") else None
            out["deployer_history"] = (fetch_deployer_history(client, depl, cache=cache) if depl else None)
        except Exception as e:
            warnings.append(f"deployer_history: {e}")
            out["deployer_history"] = None
        try:
            out["dexscreener"] = fetch_dexscreener(client, mint)
        except Exception as e:
            warnings.append(f"dexscreener: {e}")
            out["dexscreener"] = None
        try:
            out["jupiter"] = fetch_jupiter(client, mint)
        except Exception as e:
            warnings.append(f"jupiter: {e}")
            out["jupiter"] = None
        lp_burn: Dict[str, Any] = {}
        try:
            dex = out.get("dexscreener") or {}
            pairs = dex.get("pairs") or []
            lp_burn = fetch_lp_burn_data(client, pairs, cache=cache)
        except Exception as e:
            log.warning("lp_burn analysis failed: %s", e)
        out["lp_burn"] = lp_burn

        # Honeypot detection via Jupiter quote simulation (free, no key).
        # Runs against the same `out` snapshot so freeze/concentration
        # heuristics see fresh data.
        try:
            from services.honeypot import analyze_honeypot
            out["honeypot"] = analyze_honeypot(mint, out, rpc=rpc)
        except Exception as e:
            warnings.append(f"honeypot: {e}")
            out["honeypot"] = None

        # Volume authenticity / wash detection (F3 PR-A). Read-only, safe to
        # fail \u2014 never block a scan because of wash detection.
        try:
            from services.volume_authenticity import analyze as analyze_volume
            dex_block = out.get("dexscreener") or {}
            primary = (dex_block.get("primary_pair") or {}) if isinstance(dex_block, dict) else {}
            pair_addr = primary.get("pairAddress") or primary.get("pair_address") or ""
            out["volume_authenticity"] = analyze_volume(
                mint=mint,
                dexscreener_block=dex_block,
                pair_address=pair_addr,
                rpc=rpc,
            )
        except Exception as e:
            warnings.append(f"volume_authenticity: {e}")
            out["volume_authenticity"] = None

        # Bundle / BRI analysis (opt-in via include_bundles=True or always via /api/bundles)
        out["bundles"] = None
        if include_bundles:
            try:
                from services.bundle_detector import analyze_bundles
                mi = out.get("mint_info") or {}
                token_supply = float(mi.get("supply") or 0)
                out["bundles"] = analyze_bundles(
                    holders_out, token_supply, rpc=rpc, wallet_cap=INLINE_BUNDLE_WALLET_CAP)
            except Exception as e:
                warnings.append(f"bundles: {e}")
                out["bundles"] = None

        # --------------------------------------------------------------
        # Risk modifiers (F1/F2/F4). Each modifier is fail-soft and gated
        # by its own env var (e.g. BCVS_ENABLED). When all are disabled
        # this block is a no-op except for an empty `risk_modifiers` key.
        # --------------------------------------------------------------
        modifiers: Dict[str, Any] = {}

        # F1 — Bonding Curve Velocity Score (Pump.fun only).
        try:
            from services.pumpfun_velocity import analyze as analyze_bcvs, ENABLED as BCVS_ON
            if BCVS_ON:
                modifiers["bcvs"] = analyze_bcvs(mint)
        except Exception as e:
            warnings.append(f"bcvs: {e}")

        # F2 — Cluster Early-Buyer Entity Recurrence.
        # Compares the new mint's first-N buyer cohort against a local DB
        # of rugged-token cohorts harvested from the digest service.
        # Cold-starts as `insufficient_history` until ~25 rug cohorts exist.
        try:
            from services.ceber import analyze as analyze_ceber, ENABLED as CEBER_ON
            if CEBER_ON:
                modifiers["ceber"] = analyze_ceber(mint)
        except Exception as e:
            warnings.append(f"ceber: {e}")

        # F4 — MEV Sandwich Intensity Score (MSIS).
        # Scans the first ~100 swaps on the mint for sandwich-attack
        # triplets (attacker buy → victim buy → attacker sell within a
        # tight slot window) and measures the share of SOL volume that
        # flowed through them. ≥40% → FAIL, 15–39% → WARN, <15% → PASS.
        # See backend/services/msis.py for the spec-aligned implementation.
        try:
            from services.msis import analyze as analyze_msis, ENABLED as MSIS_ON
            if MSIS_ON:
                modifiers["msis"] = analyze_msis(mint)
        except Exception as e:
            warnings.append(f"msis: {e}")

        # F3 — Copycat Mint Similarity Score (CMSS).
        # Compares the candidate's name/symbol against (1) DexScreener's
        # Solana boosted-trending list and (2) recent alerts from the
        # shared digest DB (when available). FAIL on a trending-list hit
        # (impersonation of a hyped token); WARN on a recent-alert hit
        # (echo of something already alerted in the last 48h).
        try:
            from services.cmss import analyze as analyze_cmss, ENABLED as CMSS_ON
            if CMSS_ON:
                jup_block = out.get("jupiter") or {}
                md_block = out.get("metadata") or {}
                cand_name = (jup_block.get("name") or md_block.get("name") or "") if isinstance(jup_block, dict) else ""
                cand_symbol = (jup_block.get("symbol") or md_block.get("symbol") or "") if isinstance(jup_block, dict) else ""
                # Defensive — metadata may be the only source
                if not cand_name and isinstance(md_block, dict):
                    cand_name = md_block.get("name") or ""
                if not cand_symbol and isinstance(md_block, dict):
                    cand_symbol = md_block.get("symbol") or ""
                modifiers["cmss"] = analyze_cmss(mint, name=cand_name, symbol=cand_symbol)
        except Exception as e:
            warnings.append(f"cmss: {e}")

        out["risk_modifiers"] = modifiers
        out["risk"] = compute_risk(out)
        return out
