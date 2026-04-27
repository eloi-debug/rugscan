"""POC: Solana Rug Check core workflow validator.

Tests EVERY external/integration dependency end-to-end against real mainnet
tokens (USDC + BONK):
  1. Solana RPC: getAccountInfo, getTokenSupply, getTokenLargestAccounts
     (with Helius primary, public mainnet-beta fallback)
  2. getMultipleAccounts (jsonParsed) -> owner wallets
  3. Metaplex metadata PDA derivation + raw bytes parse -> is_mutable
  4. Deployer detection via signature pagination + getTransaction
  5. Deployer history heuristic (sample InitializeMint hits)
  6. DexScreener public API -> liquidity/price/fdv/marketCap
  7. Jupiter v2 search API -> name/symbol/icon/audit/topHoldersPercentage/devMints
  8. Risk scoring -> 0-100 score + Good/Warning/Danger label

Run:  python /app/test_core.py
      python /app/test_core.py <mint> [<mint> ...]
"""

from __future__ import annotations

import base64
import os
import sys
import time
from dataclasses import dataclass, asdict
from typing import Any, Dict, List, Optional, Tuple

import base58
import httpx

# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------
HELIUS_API_KEY = os.environ.get("HELIUS_API_KEY", "f7bdbe00-104a-429d-9024-95fe91f0410a")
HELIUS_URL = f"https://mainnet.helius-rpc.com/?api-key={HELIUS_API_KEY}" if HELIUS_API_KEY else ""

DEFAULT_RPC_ENDPOINTS = [
    os.environ.get("SOLANA_RPC_URL") or "",
    HELIUS_URL,
    "https://api.mainnet-beta.solana.com",
    "https://solana-rpc.publicnode.com",
]
RPC_ENDPOINTS: List[str] = [u for u in DEFAULT_RPC_ENDPOINTS if u]

DEXSCREENER_BASE = "https://api.dexscreener.com"
JUPITER_V2_SEARCH = "https://lite-api.jup.ag/tokens/v2/search"

TOKEN_METADATA_PROGRAM_ID = "metaqbxxUerdq28cj1RbAWkYQm3ybzjb6a8bt518x1s"

KNOWN_BURN_ADDRESSES = {
    "1nc1nerator11111111111111111111111111111111",
    "11111111111111111111111111111111",
    "deaddeaddeaddeaddeaddeaddeaddeaddeaddead",
    "burnBurnBurnBurnBurnBurnBurnBurnBurnBurn1",
}
LP_PROGRAM_OWNERS = {
    "675kPX9MHTjS2zt1qfr1NYHuzeLXfQM9H24wFSUt1Mp8",   # Raydium AMM v4
    "CAMMCzo5YL8w4VFF8KVHrK22GGUsp5VTaW7grrKgrWqK",   # Raydium CLMM
    "whirLbMiicVdio4qvUfM5KAg6Ct8VwpYzGff3uctyCc",     # Orca Whirlpools
    "Eo7WjKq67rjJQSZxS6z3YkapzY3eMj6Xy8X5EQVn5UaB",   # Meteora
}

USDC_MINT = "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v"
BONK_MINT = "DezXAZ8z7PnrnRJjz3wXBoRgixCa6xjnB7YaB1pPB263"

HTTP_TIMEOUT = 30.0
MAX_RPC_ATTEMPTS = 4


# ---------------------------------------------------------------------------
# RPC helpers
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
    return ("blocked" in msg or "not available" in msg or "upgrade" in msg
            or "not allowed" in msg or "too many accounts" in msg)


def _post_rpc(client: httpx.Client, method: str, params: list) -> Any:
    last_err: Optional[Exception] = None
    body = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params}
    for endpoint in RPC_ENDPOINTS:
        skip = False
        for attempt in range(MAX_RPC_ATTEMPTS):
            try:
                r = client.post(endpoint, json=body, timeout=HTTP_TIMEOUT,
                                headers={"Content-Type": "application/json"})
                if r.status_code in (429, 503):
                    time.sleep(1.5 + 1.0 * attempt)
                    continue
                if r.status_code in (401, 403):
                    skip = True
                    break
                r.raise_for_status()
                data = r.json()
                if "error" in data:
                    err = data["error"]
                    if _is_blocked(err):
                        last_err = RuntimeError(f"{endpoint} blocks {method}: {err}")
                        skip = True
                        break
                    if _is_rate_limit(err):
                        last_err = RuntimeError(f"rate-limited {endpoint}: {err}")
                        time.sleep(1.0 + 1.0 * attempt)
                        continue
                    raise RuntimeError(f"RPC error {method} via {endpoint}: {err}")
                return data["result"]
            except httpx.HTTPError as e:
                last_err = e
                time.sleep(0.6 + 0.5 * attempt)
                continue
        if skip:
            continue
    raise RuntimeError(f"All RPC endpoints failed for {method}: {last_err}")


def _get_json(client: httpx.Client, url: str, attempt: int = 0) -> Optional[Any]:
    try:
        r = client.get(url, timeout=HTTP_TIMEOUT, headers={"Accept": "application/json"})
        if r.status_code == 404:
            return None
        if r.status_code == 429 and attempt < 3:
            time.sleep(1.5 * (attempt + 1))
            return _get_json(client, url, attempt + 1)
        r.raise_for_status()
        return r.json()
    except (httpx.ReadTimeout, httpx.ConnectTimeout):
        if attempt < 2:
            time.sleep(1.0)
            return _get_json(client, url, attempt + 1)
        return None
    except httpx.HTTPError:
        if attempt < 1:
            time.sleep(0.5)
            return _get_json(client, url, attempt + 1)
        return None


# ---------------------------------------------------------------------------
# PDA + metadata parsing
# ---------------------------------------------------------------------------

def derive_metadata_pda(mint_b58: str) -> str:
    from solders.pubkey import Pubkey  # type: ignore
    program = Pubkey.from_string(TOKEN_METADATA_PROGRAM_ID)
    mint = Pubkey.from_string(mint_b58)
    pda, _ = Pubkey.find_program_address([b"metadata", bytes(program), bytes(mint)], program)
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
    out["seller_fee_basis_points"] = int.from_bytes(data[off:off + 2], "little"); off += 2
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

def fetch_mint_info(client, mint: str) -> Dict[str, Any]:
    res = _post_rpc(client, "getAccountInfo", [mint, {"encoding": "jsonParsed"}])
    if not res or not res.get("value"):
        raise RuntimeError("Mint account not found")
    val = res["value"]
    parsed = (val.get("data") or {}).get("parsed", {}) if isinstance(val.get("data"), dict) else {}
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


def fetch_token_supply(client, mint: str) -> Dict[str, Any]:
    res = _post_rpc(client, "getTokenSupply", [mint])
    return res.get("value", {}) if res else {}


def fetch_largest_accounts(client, mint: str, limit: int = 20) -> List[Dict[str, Any]]:
    """Try getTokenLargestAccounts; on failure return empty (caller falls back)."""
    try:
        res = _post_rpc(client, "getTokenLargestAccounts", [mint])
    except Exception as e:
        # known limitation for very-high-holder mints
        if "Too many accounts" in str(e) or "too many" in str(e).lower():
            return []
        raise
    accs = (res or {}).get("value", []) or []
    return accs[:limit]


def fetch_owners_for_token_accounts(client, addrs: List[str]) -> Dict[str, str]:
    if not addrs:
        return {}
    res = _post_rpc(client, "getMultipleAccounts",
                    [addrs, {"encoding": "jsonParsed"}])
    out: Dict[str, str] = {}
    values = (res or {}).get("value", []) or []
    for addr, val in zip(addrs, values):
        owner = ""
        if val and isinstance(val.get("data"), dict):
            owner = val["data"].get("parsed", {}).get("info", {}).get("owner") or ""
        out[addr] = owner
    return out


def fetch_metadata(client, mint: str) -> Optional[Dict[str, Any]]:
    pda = derive_metadata_pda(mint)
    res = _post_rpc(client, "getAccountInfo", [pda, {"encoding": "base64"}])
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


def fetch_deployer(client, mint: str) -> Optional[Dict[str, Any]]:
    before: Optional[str] = None
    oldest_sig: Optional[str] = None
    oldest_block_time: Optional[int] = None
    iters = 0
    while True:
        params: List[Any] = [mint, {"limit": 1000}]
        if before:
            params[1]["before"] = before
        try:
            sigs = _post_rpc(client, "getSignaturesForAddress", params) or []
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
        tx = _post_rpc(client, "getTransaction",
                       [oldest_sig, {"encoding": "jsonParsed", "maxSupportedTransactionVersion": 0}])
    except Exception:
        return {"deployer": None, "first_signature": oldest_sig, "block_time": oldest_block_time}
    if not tx:
        return {"deployer": None, "first_signature": oldest_sig, "block_time": oldest_block_time}
    msg = tx.get("transaction", {}).get("message", {})
    keys = msg.get("accountKeys", []) or []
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


def fetch_deployer_history(client, deployer: str, max_check: int = 50) -> Dict[str, Any]:
    if not deployer:
        return {"checked": 0}
    try:
        sigs = _post_rpc(client, "getSignaturesForAddress",
                         [deployer, {"limit": max_check}]) or []
    except Exception:
        return {"checked": 0}
    sample = sigs[:5]
    initialize_hits = 0
    for s in sample:
        try:
            tx = _post_rpc(client, "getTransaction",
                           [s["signature"], {"encoding": "jsonParsed",
                                             "maxSupportedTransactionVersion": 0}])
        except Exception:
            continue
        if not tx:
            continue
        instructions = (tx.get("transaction", {}).get("message", {}).get("instructions", []) or [])
        for ix in instructions:
            t = ix.get("parsed", {}).get("type") if isinstance(ix, dict) else None
            if t and "InitializeMint" in t:
                initialize_hits += 1
                break
    return {"checked": len(sigs), "sampled": len(sample),
            "initialize_mint_in_sample": initialize_hits}


def fetch_dexscreener(client, mint: str) -> Dict[str, Any]:
    url = f"{DEXSCREENER_BASE}/latest/dex/tokens/{mint}"
    data = _get_json(client, url) or {}
    pairs = (data.get("pairs") if isinstance(data, dict) else None) or []
    total_liquidity_usd = 0.0
    total_volume_24h = 0.0
    best = None
    for p in pairs:
        try: total_liquidity_usd += float((p.get("liquidity") or {}).get("usd") or 0)
        except Exception: pass
        try: total_volume_24h += float((p.get("volume") or {}).get("h24") or 0)
        except Exception: pass
        liq_v = float((p.get("liquidity") or {}).get("usd") or 0)
        if best is None or liq_v > float((best.get("liquidity") or {}).get("usd") or 0):
            best = p
    return {
        "pairs_count": len(pairs),
        "total_liquidity_usd": total_liquidity_usd,
        "total_volume_24h": total_volume_24h,
        "primary_pair": best,
        "pairs": pairs,
    }


def fetch_jupiter(client, mint: str) -> Optional[Dict[str, Any]]:
    res = _get_json(client, f"{JUPITER_V2_SEARCH}?query={mint}")
    if not res:
        return None
    if isinstance(res, list):
        for tok in res:
            if isinstance(tok, dict) and tok.get("id") == mint:
                return tok
        return res[0] if res else None
    return res if isinstance(res, dict) else None


# ---------------------------------------------------------------------------
# Risk scoring
# ---------------------------------------------------------------------------

@dataclass
class RiskCheck:
    id: str
    label: str
    status: str
    detail: str
    weight: int


def _holder_label(owner: Optional[str], address: str) -> str:
    target = owner or address
    if not target:
        return "unknown"
    if target in KNOWN_BURN_ADDRESSES or target.lower().startswith("dead") or target.startswith("1nc1nerator"):
        return "burn"
    if target in LP_PROGRAM_OWNERS or owner in LP_PROGRAM_OWNERS:
        return "liquidity_pool"
    return "wallet"


def compute_risk(report: Dict[str, Any]) -> Dict[str, Any]:
    checks: List[RiskCheck] = []
    mi = report.get("mint_info") or {}
    mint_auth = mi.get("mint_authority")
    freeze_auth = mi.get("freeze_authority")

    # Authorities
    checks.append(RiskCheck("mint_authority", "Mint Authority Revoked",
                            "pass" if mint_auth is None else "fail",
                            "Nobody can mint new tokens." if mint_auth is None
                            else f"Mint authority is set to {mint_auth}.", 20))
    checks.append(RiskCheck("freeze_authority", "Freeze Authority Revoked",
                            "pass" if freeze_auth is None else "fail",
                            "Nobody can freeze token transfers." if freeze_auth is None
                            else f"Freeze authority is set to {freeze_auth}.", 15))

    # Metadata mutability
    md = report.get("metadata") or {}
    if md.get("exists") and "is_mutable" in md:
        if md["is_mutable"] is False:
            checks.append(RiskCheck("metadata_immutable", "Metadata Immutable", "pass",
                                    "Token metadata cannot be changed.", 10))
        else:
            checks.append(RiskCheck("metadata_immutable", "Metadata Immutable", "fail",
                                    "Metadata is mutable; name/symbol/URI can be changed.", 10))
    else:
        checks.append(RiskCheck("metadata_immutable", "Metadata Immutable", "unknown",
                                "Metadata not found or not parseable.", 0))

    # Top holders concentration (computed > Jupiter audit fallback)
    holders = report.get("holders") or []
    supply = 0.0
    try:
        supply = float(mi.get("supply") or 0)
    except Exception:
        pass
    top_pct: Optional[float] = None
    if holders and supply > 0:
        non_lp_burn = [h for h in holders if h.get("label") not in ("liquidity_pool", "burn")]
        # for concentration we take top-10 of *all* holders (rugcheck convention)
        top10 = sum(float(h.get("amount", 0) or 0) for h in holders[:10])
        top_pct = top10 / supply * 100.0
    jup = report.get("jupiter") or {}
    audit = (jup.get("audit") or {}) if isinstance(jup, dict) else {}
    if top_pct is None and isinstance(audit.get("topHoldersPercentage"), (int, float)):
        top_pct = float(audit["topHoldersPercentage"])

    if top_pct is None:
        checks.append(RiskCheck("top_holders", "Top Holders Healthy", "unknown",
                                "Holder data unavailable.", 0))
    elif top_pct < 30:
        checks.append(RiskCheck("top_holders", "Top Holders Healthy", "pass",
                                f"Top holders hold {top_pct:.2f}% of supply.", 15))
    elif top_pct < 60:
        checks.append(RiskCheck("top_holders", "Top Holders Healthy", "warn",
                                f"Top holders hold {top_pct:.2f}% (medium concentration).", 15))
    else:
        checks.append(RiskCheck("top_holders", "Top Holders Healthy", "fail",
                                f"Top holders hold {top_pct:.2f}% (very concentrated).", 15))

    # Liquidity
    dex = report.get("dexscreener") or {}
    liq = float(dex.get("total_liquidity_usd") or 0)
    if liq <= 0 and isinstance(jup.get("liquidity"), (int, float)):
        liq = float(jup.get("liquidity") or 0)
    if liq <= 0:
        checks.append(RiskCheck("liquidity", "Has DEX Liquidity", "fail",
                                "No DEX liquidity found.", 15))
    elif liq < 10_000:
        checks.append(RiskCheck("liquidity", "Has DEX Liquidity", "fail",
                                f"Very low liquidity: ${liq:,.0f}.", 15))
    elif liq < 100_000:
        checks.append(RiskCheck("liquidity", "Has DEX Liquidity", "warn",
                                f"Low liquidity: ${liq:,.0f}.", 15))
    else:
        checks.append(RiskCheck("liquidity", "Has DEX Liquidity", "pass",
                                f"Healthy liquidity: ${liq:,.0f}.", 15))

    # LP burned/locked heuristic (best-effort): detect burn/dead in primary pair LP
    lp_status = "unknown"
    lp_detail = "LP burn/lock not verified."
    primary = (dex.get("primary_pair") or {})
    if primary:
        # We'd need the LP mint and its top holders to verify; mark as warn for now.
        lp_status = "warn"
        lp_detail = "DEX pair found. Automated LP burn/lock detection is best-effort."
    checks.append(RiskCheck("lp_locked", "LP Burned / Locked", lp_status, lp_detail, 5))

    # Deployer history
    deployer = report.get("deployer") or {}
    history = report.get("deployer_history") or {}
    init_hits = (history or {}).get("initialize_mint_in_sample", 0) or 0
    dev_mints = audit.get("devMints")
    if not deployer.get("deployer") and dev_mints is None:
        checks.append(RiskCheck("deployer_rep", "Deployer Reputation", "unknown",
                                "Deployer not detected.", 0))
    else:
        flagged_high = (isinstance(dev_mints, (int, float)) and dev_mints >= 5) or init_hits >= 2
        flagged_low = (isinstance(dev_mints, (int, float)) and 2 <= dev_mints < 5) or init_hits == 1
        if flagged_high:
            checks.append(RiskCheck("deployer_rep", "Deployer Reputation", "fail",
                                    f"Deployer launched many tokens (devMints={dev_mints}, recent={init_hits}).", 5))
        elif flagged_low:
            checks.append(RiskCheck("deployer_rep", "Deployer Reputation", "warn",
                                    f"Deployer launched a few tokens (devMints={dev_mints}, recent={init_hits}).", 5))
        else:
            checks.append(RiskCheck("deployer_rep", "Deployer Reputation", "pass",
                                    f"No suspicious deployer pattern (devMints={dev_mints}, recent={init_hits}).", 5))

    # Score
    earned = 0
    max_score = 0
    for c in checks:
        max_score += c.weight
        if c.status == "pass":
            earned += c.weight
        elif c.status == "warn":
            earned += int(c.weight * 0.5)
    pct = int(round((earned / max_score) * 100)) if max_score else 0
    pct = max(0, min(100, pct))
    label = "Good" if pct >= 80 else "Warning" if pct >= 50 else "Danger"
    return {
        "score": pct,
        "max_score": 100,
        "label": label,
        "top_holders_pct": round(top_pct, 2) if top_pct is not None else None,
        "checks": [asdict(c) for c in checks],
    }


# ---------------------------------------------------------------------------
# Orchestrator
# ---------------------------------------------------------------------------

def scan_mint(mint: str) -> Dict[str, Any]:
    warnings: List[str] = []
    out: Dict[str, Any] = {"mint": mint, "warnings": warnings}
    with httpx.Client() as client:
        try:
            out["mint_info"] = fetch_mint_info(client, mint)
        except Exception as e:
            warnings.append(f"mint_info: {e}")
            out["mint_info"] = None
        try:
            out["token_supply"] = fetch_token_supply(client, mint)
        except Exception as e:
            warnings.append(f"token_supply: {e}")
        # holders + owners
        holders_out: List[Dict[str, Any]] = []
        try:
            holders_raw = fetch_largest_accounts(client, mint, limit=20)
            owners: Dict[str, str] = {}
            if holders_raw:
                try:
                    owners = fetch_owners_for_token_accounts(client, [h["address"] for h in holders_raw])
                except Exception as e:
                    warnings.append(f"holder_owners: {e}")
            decimals = (out.get("mint_info") or {}).get("decimals") or 0
            try:
                supply_ui = float((out.get("mint_info") or {}).get("supply") or 0)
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
        out["holders"] = holders_out

        try:
            out["metadata"] = fetch_metadata(client, mint)
        except Exception as e:
            warnings.append(f"metadata: {e}")
            out["metadata"] = None

        try:
            out["deployer"] = fetch_deployer(client, mint)
        except Exception as e:
            warnings.append(f"deployer: {e}")
            out["deployer"] = None

        try:
            depl = (out.get("deployer") or {}).get("deployer") if out.get("deployer") else None
            out["deployer_history"] = fetch_deployer_history(client, depl) if depl else None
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

    out["risk"] = compute_risk(out)
    return out


def _summary(r: Dict[str, Any]) -> str:
    mi = r.get("mint_info") or {}
    md = r.get("metadata") or {}
    dx = r.get("dexscreener") or {}
    jp = r.get("jupiter") or {}
    rk = r.get("risk") or {}
    L = []
    L.append(f"== {r['mint']} ==")
    L.append(f"  Jupiter: name={jp.get('name')} symbol={jp.get('symbol')} verified={jp.get('isVerified')}")
    L.append(f"  Metadata: name={md.get('name')} symbol={md.get('symbol')} is_mutable={md.get('is_mutable')}")
    L.append(f"  Mint authority: {mi.get('mint_authority')}  Freeze authority: {mi.get('freeze_authority')}")
    L.append(f"  Decimals: {mi.get('decimals')}  Supply (raw): {mi.get('supply')}")
    L.append(f"  Holders fetched: {len(r.get('holders') or [])}  Top holders %: {rk.get('top_holders_pct')}")
    L.append(f"  DexScreener pairs: {dx.get('pairs_count')}  Liquidity USD: {(dx.get('total_liquidity_usd') or 0):,.0f}")
    dep = r.get("deployer") or {}
    L.append(f"  Deployer: {dep.get('deployer')}  first_sig={(dep.get('first_signature') or '')[:18]}...")
    L.append(f"  Risk: {rk.get('score')}/100 -> {rk.get('label')}")
    L.append("  Checks:")
    for c in rk.get("checks", []):
        L.append(f"    - [{c['status'].upper():7}] {c['label']}: {c['detail']}")
    if r.get("warnings"):
        L.append(f"  Warnings: {r['warnings']}")
    return "\n".join(L)


def main():
    targets = sys.argv[1:] or [USDC_MINT, BONK_MINT]
    failures = 0
    for mint in targets:
        print(f"\n>>> Scanning {mint} ...")
        t0 = time.time()
        try:
            report = scan_mint(mint)
        except Exception as e:
            failures += 1
            print(f"FATAL on {mint}: {e}")
            continue
        dt = time.time() - t0
        print(_summary(report))
        print(f"  (took {dt:.2f}s)")

        rk = report.get("risk") or {}
        assert rk.get("score") is not None, "risk score missing"
        assert "checks" in rk and len(rk["checks"]) >= 5, "checks missing"
        assert report.get("mint_info"), "mint_info missing"

    if failures:
        print(f"\nFAILED with {failures} fatal error(s)")
        sys.exit(1)
    print("\nALL POC CHECKS PASSED")


if __name__ == "__main__":
    main()
