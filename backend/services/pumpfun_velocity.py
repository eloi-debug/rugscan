"""Bonding Curve Velocity Score (BCVS / F1).

Measures how fast a Pump.fun token's bonding curve completed and how many
distinct buy events drove it. Fast-and-thin completions are dominated by
insider bots (see MELT, arXiv:2602.13480v2; Pisa, arXiv:2602.14860v1) and
correlate strongly with post-migration dumps.

The module is intentionally fail-soft:

- A non-Pump.fun mint returns {is_pumpfun: false, ...} with penalty 0.
- Any RPC error returns {ok: false, ...} with penalty 0 — we never penalize
  a token because our infra failed.
- The whole module is gated by BCVS_ENABLED. When disabled, analyze() is
  never called by the scanner.

Architecture (sync V1):

  1. Derive the bonding-curve PDA from (mint, Pump.fun program ID).
  2. getAccountInfo on the PDA — if it doesn't exist OR the `complete` flag
     in the discriminator-prefixed account data is false, the token hasn't
     migrated yet → skipped_reason="not_migrated".
  3. getSignaturesForAddress on the PDA, paginated up to BCVS_MAX_SIGS.
     The earliest sig is the creation/init; the most recent slot before
     migration gives us time_to_grad.
  4. Steps_to_grad = the count of signatures we collected (caps at the page
     limit — see steps_truncated flag).

We avoid full transaction decoding (cheap on credits) and rely on signature
metadata alone, which is enough for both signals.

Sub-skill seeds to expand later:

- v2: instead of signature count, count *unique* fee-payers (= unique buyers)
- v2: detect the "Pump.fun front-end referral" flag in inner instructions to
  separate viral-organic from bot-driven completions
"""
from __future__ import annotations

import logging
import os
import time
from typing import Any, Dict, List, Optional

import httpx

try:
    from solders.pubkey import Pubkey  # type: ignore
    _SOLDERS_OK = True
except ImportError:  # pragma: no cover
    Pubkey = None       # type: ignore
    _SOLDERS_OK = False

log = logging.getLogger("rugscan.pumpfun_velocity")

# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------

def _env_bool(name: str, default: bool = False) -> bool:
    v = os.environ.get(name, str(default)).strip().lower()
    return v in ("1", "true", "yes", "on")

def _env_int(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, default))
    except (TypeError, ValueError):
        return default

ENABLED                = _env_bool("BCVS_ENABLED", False)
PUMPFUN_PROGRAM_ID     = os.environ.get(
    "PUMPFUN_PROGRAM_ID",
    "6EF8rrecthR5Dkzon8Nwu78hRvfCKubJ14M5uBEwF6P",
)
CACHE_TTL_SECONDS      = _env_int("BCVS_CACHE_TTL_SECONDS", 86_400)  # 24 h
MAX_SIGS               = _env_int("BCVS_MAX_SIGS", 1000)             # paginate ceiling
RPC_TIMEOUT_SECONDS    = _env_int("BCVS_RPC_TIMEOUT", 12)

# Thresholds (seconds / count). Tuned from arXiv:2602.14860v1 (Pump.fun
# graduation study) — median graduation ≈ 4.4 min, ≈ 457 steps.
FAST_THRESHOLD_SEC     = _env_int("BCVS_FAST_SEC", 30)
SLOW_THRESHOLD_SEC     = _env_int("BCVS_SLOW_SEC", 300)
THIN_THRESHOLD_STEPS   = _env_int("BCVS_THIN_STEPS", 100)
MID_THRESHOLD_STEPS    = _env_int("BCVS_MID_STEPS", 300)

# Penalty applied to the unified 0-100 score.
PENALTY_FAIL = _env_int("BCVS_PENALTY_FAIL", 15)
PENALTY_WARN = _env_int("BCVS_PENALTY_WARN", 7)

# ---------------------------------------------------------------------------
# PDA derivation
# ---------------------------------------------------------------------------
#
# The Pump.fun bonding-curve PDA uses the seed b"bonding-curve" plus the mint.
# We delegate the actual `find_program_address` call to `solders`, which wraps
# the canonical Rust implementation — doing this from scratch is a footgun
# because the off-curve test requires ed25519 point decompression.
#
# solders is listed in requirements.txt so production always has it. In a
# sandbox / dev env without solders, derive_bonding_curve_pda returns None
# and BCVS skips the mint with skipped_reason="no_pda_lib".

_PDA_SEED = b"bonding-curve"

def derive_bonding_curve_pda(mint_b58: str) -> Optional[str]:
    """Derive the bonding-curve PDA for a Pump.fun mint.

    Returns the base58 PDA string, or None on any failure (bad input,
    solders not installed, find_program_address raised).
    """
    if not _SOLDERS_OK:
        return None
    try:
        mint_pk    = Pubkey.from_string(mint_b58)
        program_pk = Pubkey.from_string(PUMPFUN_PROGRAM_ID)
        pda, _bump = Pubkey.find_program_address(
            [_PDA_SEED, bytes(mint_pk)],
            program_pk,
        )
        return str(pda)
    except Exception as e:
        log.debug("derive_bonding_curve_pda(%s): %s", mint_b58, e)
        return None

# ---------------------------------------------------------------------------
# In-process cache
# ---------------------------------------------------------------------------
# Bonding-curve data is immutable after migration, so we can cache aggressively.
# Keyed by mint.

_cache: Dict[str, Dict[str, Any]] = {}

def _cache_get(mint: str) -> Optional[Dict[str, Any]]:
    entry = _cache.get(mint)
    if not entry:
        return None
    if time.time() - entry["_cached_at"] > CACHE_TTL_SECONDS:
        _cache.pop(mint, None)
        return None
    return entry["data"]

def _cache_put(mint: str, data: Dict[str, Any]) -> None:
    _cache[mint] = {"_cached_at": time.time(), "data": data}

# ---------------------------------------------------------------------------
# RPC helpers — these reuse rugscan's existing _post_rpc transport by passing
# in an httpx.Client. We import lazily to avoid a circular import.
# ---------------------------------------------------------------------------

def _rpc(client: httpx.Client, method: str, params: list) -> Any:
    from services.scanner import _post_rpc  # local import — see module docstring
    return _post_rpc(client, method, params)

def _get_account_info(client: httpx.Client, pubkey: str) -> Optional[Dict[str, Any]]:
    try:
        res = _rpc(client, "getAccountInfo",
                   [pubkey, {"encoding": "base64", "commitment": "confirmed"}])
    except Exception as e:
        log.debug("getAccountInfo failed for %s: %s", pubkey, e)
        return None
    if not res:
        return None
    return res.get("value")

def _get_signatures(client: httpx.Client, pubkey: str, limit: int = 1000) -> List[Dict[str, Any]]:
    """Page through signatures oldest-to-newest. Helius caps per-call at 1000.

    We page backwards from "now" until we run out (the PDA has finite history)
    or hit MAX_SIGS. Returns the full list newest-first as Helius returns.
    """
    out: List[Dict[str, Any]] = []
    before: Optional[str] = None
    page_size = min(1000, limit)
    while len(out) < limit:
        params: List[Any] = [pubkey, {"limit": page_size}]
        if before:
            params[1]["before"] = before
        try:
            page = _rpc(client, "getSignaturesForAddress", params)
        except Exception as e:
            log.debug("getSignaturesForAddress failed for %s: %s", pubkey, e)
            break
        if not page:
            break
        out.extend(page)
        if len(page) < page_size:
            break
        before = page[-1].get("signature")
        if not before:
            break
    return out[:limit]

# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

def _classify(time_to_grad: int, steps_to_grad: int) -> Dict[str, Any]:
    """Return {band, penalty, reason}.

    Decision rule from the report:
      FAIL iff fast AND thin   (insider-completed)
      WARN iff fast OR thin    (suspicious, but could be viral)
      PASS otherwise
    """
    fast = time_to_grad < FAST_THRESHOLD_SEC
    medium_time = time_to_grad < SLOW_THRESHOLD_SEC
    thin = steps_to_grad < THIN_THRESHOLD_STEPS
    medium_steps = steps_to_grad < MID_THRESHOLD_STEPS

    # Note: bands are emitted UPPERCASE to match the rest of the risk-modifier
    # framework (CEBER, MSIS, CMSS all use PASS/WARN/FAIL). The Telegram
    # renderer in solscanner is now case-insensitive but we prefer canonical
    # casing here so downstream consumers (digest, dashboards) match.
    if fast and thin:
        return {"band": "FAIL", "penalty": PENALTY_FAIL,
                "reason": f"insider-completed: {time_to_grad}s, {steps_to_grad} steps"}
    if fast or thin:
        return {"band": "WARN", "penalty": PENALTY_WARN,
                "reason": f"fast or thin: {time_to_grad}s, {steps_to_grad} steps"}
    if medium_time or medium_steps:
        return {"band": "WARN", "penalty": PENALTY_WARN,
                "reason": f"below median: {time_to_grad}s, {steps_to_grad} steps"}
    return {"band": "PASS", "penalty": 0,
            "reason": f"healthy: {time_to_grad}s, {steps_to_grad} steps"}

def _is_curve_complete(account_data: Optional[Dict[str, Any]]) -> bool:
    """The Pump.fun bonding-curve account stores `complete: bool` at byte
    offset 48 (after the 8-byte discriminator and four u64 fields:
    virtual_token_reserves, virtual_sol_reserves, real_token_reserves,
    real_sol_reserves — 4 * 8 = 32, +8 discr +8 token_total_supply = 48).

    We're conservative: any decode error → return False ("not migrated"),
    which yields skipped_reason and zero penalty.
    """
    if not account_data:
        return False
    data = account_data.get("data")
    if not isinstance(data, list) or len(data) < 2:
        return False
    try:
        import base64
        raw = base64.b64decode(data[0])
    except Exception:
        return False
    if len(raw) < 49:
        return False
    return raw[48] == 1

def analyze(mint: str) -> Dict[str, Any]:
    """Run BCVS for a single mint. Always returns a dict; never raises.

    The returned dict always contains: enabled, ok, is_pumpfun, band,
    penalty, skipped_reason (str or None), and a `details` sub-dict.

    Callers should add the dict under `risk_modifiers.bcvs` in the scan
    response.
    """
    result: Dict[str, Any] = {
        "enabled": ENABLED,
        "ok": False,
        "is_pumpfun": False,
        "band": "skipped",
        "penalty": 0,
        "skipped_reason": None,
        "details": {},
    }
    if not ENABLED:
        result["skipped_reason"] = "disabled"
        return result

    cached = _cache_get(mint)
    if cached is not None:
        cached = dict(cached)
        cached["cached"] = True
        return cached

    pda = derive_bonding_curve_pda(mint)
    if not pda:
        result["skipped_reason"] = "no_pda_lib" if not _SOLDERS_OK else "bad_mint"
        return result
    result["details"]["bonding_curve_pda"] = pda

    try:
        with httpx.Client(timeout=RPC_TIMEOUT_SECONDS) as client:
            account = _get_account_info(client, pda)
            if account is None:
                # No bonding-curve PDA exists → not a Pump.fun token.
                result["skipped_reason"] = "not_pumpfun"
                _cache_put(mint, result)
                return result
            result["is_pumpfun"] = True

            if not _is_curve_complete(account):
                result["skipped_reason"] = "not_migrated"
                # Do NOT cache — the curve may complete later.
                return result

            sigs = _get_signatures(client, pda, limit=MAX_SIGS)
            if not sigs:
                result["skipped_reason"] = "no_signatures"
                _cache_put(mint, result)
                return result

            # Helius returns newest-first. The oldest sig has the smallest
            # blockTime — that's our creation event. The newest sig is the
            # migration tx (or close to it).
            block_times = [s.get("blockTime") for s in sigs if s.get("blockTime")]
            if not block_times:
                result["skipped_reason"] = "no_block_times"
                _cache_put(mint, result)
                return result

            time_to_grad = max(block_times) - min(block_times)
            steps_to_grad = len(sigs)
            steps_truncated = steps_to_grad >= MAX_SIGS

            cls = _classify(time_to_grad, steps_to_grad)

            result["ok"] = True
            result["band"] = cls["band"]
            result["penalty"] = cls["penalty"]
            result["details"].update({
                # Keep legacy key for any existing consumer, also expose the
                # shorter alias the Telegram renderer reads.
                "time_to_grad_seconds": time_to_grad,
                "time_to_grad_s":       time_to_grad,
                "steps_to_grad":        steps_to_grad,
                "steps_truncated":      steps_truncated,
                "reason":               cls["reason"],
                "thresholds": {
                    "fast_sec":   FAST_THRESHOLD_SEC,
                    "slow_sec":   SLOW_THRESHOLD_SEC,
                    "thin_steps": THIN_THRESHOLD_STEPS,
                    "mid_steps":  MID_THRESHOLD_STEPS,
                },
            })
            _cache_put(mint, result)
            return result
    except Exception as e:
        log.warning("BCVS analyze failed for %s: %s", mint, e)
        result["skipped_reason"] = f"rpc_error:{type(e).__name__}"
        # Do NOT cache failures — try again next time.
        return result
