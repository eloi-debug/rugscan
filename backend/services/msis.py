"""
F4 — MEV Sandwich Index Score (MSIS)
====================================

A risk modifier (parallel to F1 BCVS and F2 CEBER) that flags Solana
tokens whose **early trade tape** shows classic sandwich-attack
patterns: an attacker wallet A places a buy immediately before a
victim's buy, then a sell immediately after — pocketing the price
impact the victim paid.

Why it matters
--------------
A token that gets heavily sandwiched in its first few minutes is
either (a) extremely high-attention (so MEV bots target it), which can
be a good signal, OR (b) being deliberately pumped by a coordinated
crew using the sandwich pattern as a price-discovery game on retail.
Empirically, (b) is the common case for new launches with otherwise
clean checks — so we treat heavy early-tape sandwiching as a moderate
red flag.

Detection algorithm
-------------------
For the first ``MSIS_TX_WINDOW`` (default 100) buy/sell swap events on
the mint (oldest first), we scan a sliding window and flag a SANDWICH
incident when **all five** of the following hold:

  1. Tx ``i`` is a BUY by wallet A
  2. Tx ``j > i`` is a BUY by some other wallet V (the "victim")
  3. Tx ``k > j`` is a SELL by the SAME wallet A
  4. ``slot(k) - slot(i) <= MSIS_SLOT_WINDOW`` (default 2 slots ~ 800ms)
  5. ``k - i <= MSIS_MAX_GAP`` events (default 4) so we don't pair up
     buys and sells that happen to share a slot range hours apart in
     a low-volume tape.

Each unique (A_buy_sig, victim_sig, A_sell_sig) triple counts as one
incident. Bands:

  - **FAIL** iff incidents ≥ ``MSIS_FAIL_COUNT`` (default 3) → penalty 10
  - **WARN** iff incidents ≥ ``MSIS_WARN_COUNT`` (default 1) → penalty 5
  - else PASS

Design choices
--------------
- **Single Helius call** for the swap tape (\
  ``GET /v0/addresses/{mint}/transactions?type=SWAP&limit=100``).
  Same shape as F2 — we already know how to parse ``tokenTransfers``.
- **Fail-soft on every path**: no API key, HTTP error, malformed
  response, no swaps found → ``skipped_reason`` with penalty 0.
- **In-process cache** (TTL 1h). Early-tape signature is fixed once
  observed; re-scanning the same mint must not re-spend Helius calls.
- **Default OFF** via ``MSIS_ENABLED=false``. With MSIS off the
  modifier never runs and the response payload is identical to the
  pre-F4 contract.

Payload (consumed by ``scanner.compute_risk`` and any future Telegram
renderer):

.. code-block:: json

    {
        "enabled": true,
        "ok": false,
        "band": "WARN",
        "penalty": 5,
        "skipped_reason": "",
        "details": {
            "incidents": 1,
            "txs_inspected": 100,
            "attacker_wallets": ["wA"],
            "sample_incident": {
                "attacker": "wA",
                "victim":   "wV",
                "slot_buy": 12345,
                "slot_sell": 12346
            }
        }
    }
"""

from __future__ import annotations

import json
import logging
import os
import time
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

import httpx

log = logging.getLogger("rugscan.msis")

# ─── Configuration ──────────────────────────────────────────────────────────

ENABLED: bool = os.environ.get("MSIS_ENABLED", "false").lower() == "true"

# How many of the earliest swaps to inspect.
TX_WINDOW: int = max(1, int(os.environ.get("MSIS_TX_WINDOW", "100")))

# Max slot distance between the attacker's BUY and matching SELL.
# 2 slots ≈ 800 ms — covers Jito bundles + same-slot landings + the
# common 1-slot offset that frontrunners use to deliberately split
# buy/sell to avoid simulator collisions.
SLOT_WINDOW: int = max(0, int(os.environ.get("MSIS_SLOT_WINDOW", "2")))

# Max ordinal gap (events between buy and sell). Bounds the sliding
# window so we don't accidentally pair up coincidental buy/sell hours
# apart that happen to fall within SLOT_WINDOW of each other in
# extremely sparse tapes.
MAX_GAP: int = max(2, int(os.environ.get("MSIS_MAX_GAP", "4")))

# Band thresholds (incident counts).
FAIL_COUNT: int = max(1, int(os.environ.get("MSIS_FAIL_COUNT", "3")))
WARN_COUNT: int = max(1, int(os.environ.get("MSIS_WARN_COUNT", "1")))

# Penalties.
PENALTY_FAIL: int = int(os.environ.get("MSIS_PENALTY_FAIL", "10"))
PENALTY_WARN: int = int(os.environ.get("MSIS_PENALTY_WARN", "5"))

# Helius config (re-used).
HELIUS_API_KEY: str = os.environ.get("HELIUS_API_KEY", "")
HELIUS_BASE: str = "https://api.helius.xyz"
HTTP_TIMEOUT: float = float(os.environ.get("MSIS_HTTP_TIMEOUT", "8.0"))

# Tape-level pool detection: any wallet that appears as a mint
# counterparty in ≥ this many txs is treated as a pool/AMM.
POOL_MIN_HITS: int = max(2, int(os.environ.get("MSIS_POOL_MIN_HITS", "3")))

# Cache.
_CACHE_TTL_S: int = int(os.environ.get("MSIS_CACHE_TTL_S", "3600"))
_cache: Dict[str, Tuple[float, Dict[str, Any]]] = {}


# ─── Payload helpers ────────────────────────────────────────────────────────


def _disabled() -> Dict[str, Any]:
    return {
        "enabled": False,
        "ok": True,
        "band": None,
        "penalty": 0,
        "skipped_reason": "disabled",
        "details": {},
    }


def _skipped(reason: str, **details: Any) -> Dict[str, Any]:
    return {
        "enabled": True,
        "ok": True,
        "band": None,
        "penalty": 0,
        "skipped_reason": reason,
        "details": details,
    }


def _result(band: str, incidents: int, txs_inspected: int,
            attackers: Sequence[str],
            sample: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    if band == "FAIL":
        penalty = PENALTY_FAIL
    elif band == "WARN":
        penalty = PENALTY_WARN
    else:
        penalty = 0
    return {
        "enabled": True,
        "ok": band == "PASS",
        "band": band,
        "penalty": penalty,
        "skipped_reason": "",
        "details": {
            "incidents": incidents,
            "txs_inspected": txs_inspected,
            # Cap the wallet list so this doesn't blow up the response
            # body on noisy tapes.
            "attacker_wallets": list(attackers)[:10],
            "sample_incident": sample,
        },
    }


# ─── Helius: fetch parsed swap tape ─────────────────────────────────────────


def _fetch_swap_tape(mint: str, limit: int) -> List[Dict[str, Any]]:
    """Pull up to ``limit`` parsed SWAP transactions for ``mint`` from
    Helius. Returns the raw transaction objects sorted **oldest first**.

    Returns [] on any failure path (no API key, HTTP error, malformed).
    """
    if not HELIUS_API_KEY:
        return []
    url = f"{HELIUS_BASE}/v0/addresses/{mint}/transactions"
    params = {
        "api-key": HELIUS_API_KEY,
        "type": "SWAP",
        # Helius caps at 100/page. For TX_WINDOW > 100 we'd need pagination,
        # but the default 100 is exactly what fits a single call.
        "limit": min(100, max(1, limit)),
    }
    try:
        with httpx.Client(timeout=HTTP_TIMEOUT) as client:
            r = client.get(url, params=params)
            if r.status_code != 200:
                log.warning("msis: helius %s → %s", mint, r.status_code)
                return []
            data = r.json()
            if not isinstance(data, list):
                return []
    except (httpx.HTTPError, json.JSONDecodeError) as e:
        log.warning("msis: helius fetch failed for %s: %s", mint, e)
        return []

    # Sort ascending by timestamp.
    return sorted(data, key=lambda t: t.get("timestamp") or 0)


# ─── Swap classification ────────────────────────────────────────────────────


# Quote-asset mints that may legitimately appear in `tokenTransfers`
# alongside MINT in a normal retail swap (the user paying with these).
# Helius emits WSOL in `tokenTransfers` when SPL wrapping happens, and
# also for USDC/USDT-quoted swaps. Anything in this set is NOT counted
# toward the "multi-mint router" heuristic.
_QUOTE_MINTS: Set[str] = {
    "So11111111111111111111111111111111111111112",                  # WSOL
    "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v",                  # USDC
    "Es9vMFrzaCERmJfrF4H2FYD4KCoNkY11McCe8BenwNYB",                  # USDT
}


def _classify_swap(tx: Dict[str, Any], mint: str,
                   pools: Optional[Set[str]] = None) -> Optional[Dict[str, Any]]:
    """Reduce a Helius parsed transaction down to a single canonical
    swap event involving ``mint``:

        {
            "wallet":    "<user wallet>",
            "side":      "buy" | "sell",
            "slot":      <int>,
            "timestamp": <int>,
            "signature": "<sig>",
        }

    Or ``None`` if the tx doesn't contain a clean buy/sell of ``mint``
    by a single user wallet.

    The user is identified as the wallet that appears on EXACTLY ONE
    side of the mint ledger in this tx, is NOT the same wallet as the
    mint's counterparty (no pool-rebalance), and is NOT a known pool
    (passed via ``pools``). The pool/AMM side is the OTHER wallet on
    the mint ledger.

    Pool/router detection rules:
      * A wallet is treated as a POOL if it appears as BOTH sender AND
        receiver of ``mint`` in this same tx (rebalance pattern).
      * A wallet that touches ≥2 distinct NON-quote mints in this tx
        is treated as a multi-leg ROUTER and excluded.
      * Any wallet in ``pools`` (passed in by ``analyze`` after a tape
        sweep) is also excluded.

    Direction (buy vs sell) is determined by the side the user wallet
    sits on in the mint transfer: receiver = buy, sender = sell.
    """
    transfers = tx.get("tokenTransfers") or []
    if not transfers:
        return None

    pools = pools or set()

    # Track which NON-quote mints each wallet touches in this tx. A
    # retail user buying MINT with WSOL touches {MINT}; the AMM pool
    # also touches {MINT}. A multi-leg router touches 2+ non-quote mints.
    wallet_non_quote_mints: Dict[str, Set[str]] = {}
    senders_of_mint: Set[str] = set()
    receivers_of_mint: Set[str] = set()
    for t in transfers:
        m = t.get("mint")
        s = t.get("fromUserAccount")
        r = t.get("toUserAccount")
        if m and m not in _QUOTE_MINTS:
            if s:
                wallet_non_quote_mints.setdefault(s, set()).add(m)
            if r:
                wallet_non_quote_mints.setdefault(r, set()).add(m)
        if m == mint:
            if s:
                senders_of_mint.add(s)
            if r:
                receivers_of_mint.add(r)

    if not senders_of_mint and not receivers_of_mint:
        return None

    # Pool-rebalance: a wallet sends AND receives MINT in this tx.
    pool_rebalance: Set[str] = senders_of_mint & receivers_of_mint

    # Multi-leg router: touches 2+ distinct non-quote mints.
    routers: Set[str] = {w for w, ms in wallet_non_quote_mints.items()
                         if len(ms) > 1}

    excluded = pool_rebalance | routers | pools

    user_buyers  = receivers_of_mint - excluded
    user_sellers = senders_of_mint   - excluded

    # If the SAME wallet shows up on both sides of MINT after filtering,
    # something's off — skip.
    same_wallet_both_sides = user_buyers & user_sellers
    user_buyers  -= same_wallet_both_sides
    user_sellers -= same_wallet_both_sides

    # Tape-level: drop any candidate that the caller flagged as a pool.
    # (Redundant with `excluded` above but kept explicit.)
    user_buyers  -= pools
    user_sellers -= pools

    # Disambiguate buy vs sell when both sides have candidates.
    #
    # In a clean retail BUY, the user RECEIVES MINT and SENDS a quote
    # asset (WSOL/USDC). In a clean retail SELL, the user SENDS MINT
    # and RECEIVES a quote asset. So we filter:
    #   - buyer candidates must ALSO appear as a quote-asset SENDER
    #   - seller candidates must ALSO appear as a quote-asset RECEIVER
    # If after filtering one side is empty and the other has candidates,
    # we have a clean direction.
    #
    # If the tx has NO quote-asset transfer at all (simple pool→user
    # transfer with no SOL leg in tokenTransfers — SOL is in
    # `nativeTransfers`), AND we have the pool identified externally via
    # `pools`, the remaining wallet on each side IS the user.
    if user_buyers and user_sellers:
        quote_senders: Set[str] = set()
        quote_receivers: Set[str] = set()
        any_quote = False
        for t in transfers:
            if (t.get("mint") or "") in _QUOTE_MINTS:
                any_quote = True
                if t.get("fromUserAccount"):
                    quote_senders.add(t["fromUserAccount"])
                if t.get("toUserAccount"):
                    quote_receivers.add(t["toUserAccount"])
        if any_quote:
            buyers_with_quote_send  = user_buyers  & quote_senders
            sellers_with_quote_recv = user_sellers & quote_receivers
            if buyers_with_quote_send and not sellers_with_quote_recv:
                user_buyers = buyers_with_quote_send
                user_sellers = set()
            elif sellers_with_quote_recv and not buyers_with_quote_send:
                user_sellers = sellers_with_quote_recv
                user_buyers = set()
            else:
                # Ambiguous — either both have a matching quote leg or
                # neither (SOL on native side only — unresolvable here).
                return None
        else:
            # No quote leg in tokenTransfers. With pools excluded already,
            # the only way both sides still have candidates is two retail
            # wallets swapping mint in opposite directions (multi-user
            # bundle) — ambiguous, skip.
            return None

    if not user_buyers and not user_sellers:
        return None

    # Take the FIRST candidate deterministically (sorted) for repro.
    wallet = sorted(user_buyers or user_sellers)[0]
    side   = "buy" if user_buyers else "sell"

    return {
        "wallet":    wallet,
        "side":      side,
        "slot":      int(tx.get("slot") or 0),
        "timestamp": int(tx.get("timestamp") or 0),
        "signature": tx.get("signature") or "",
    }


# ─── Sandwich detection ─────────────────────────────────────────────────────


def _detect_sandwiches(events: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Walk the chronologically-ordered swap-event list and return one
    dict per detected sandwich incident. Each (attacker_buy_sig,
    victim_sig, attacker_sell_sig) triple is counted at most once
    (de-duplicated by the attacker's BUY signature).
    """
    incidents: List[Dict[str, Any]] = []
    used_buy_sigs: Set[str] = set()

    n = len(events)
    for i in range(n):
        a_buy = events[i]
        if a_buy["side"] != "buy":
            continue
        if a_buy["signature"] in used_buy_sigs:
            continue
        attacker = a_buy["wallet"]
        if not attacker:
            continue

        # Look forward for the attacker's matching SELL within MAX_GAP
        # events AND SLOT_WINDOW slots, with at least one OTHER wallet's
        # BUY (the "victim") in between.
        saw_victim = False
        victim_sig: Optional[str] = None
        victim_wallet: Optional[str] = None
        for j in range(i + 1, min(n, i + 1 + MAX_GAP)):
            ev = events[j]
            slot_delta = ev["slot"] - a_buy["slot"]
            if slot_delta > SLOT_WINDOW:
                # Slot bound exceeded; further events will only be later.
                break
            if ev["side"] == "buy" and ev["wallet"] != attacker:
                # Found a candidate victim.
                if not saw_victim:
                    saw_victim = True
                    victim_sig = ev["signature"]
                    victim_wallet = ev["wallet"]
                continue
            if ev["side"] == "sell" and ev["wallet"] == attacker and saw_victim:
                incidents.append({
                    "attacker":  attacker,
                    "victim":    victim_wallet,
                    "slot_buy":  a_buy["slot"],
                    "slot_sell": ev["slot"],
                    "buy_sig":   a_buy["signature"],
                    "victim_sig": victim_sig,
                    "sell_sig":  ev["signature"],
                })
                used_buy_sigs.add(a_buy["signature"])
                break
    return incidents


# ─── Public entry point ─────────────────────────────────────────────────────


def analyze(mint: str) -> Dict[str, Any]:
    """Score a Solana mint for early-tape MEV sandwich activity.

    Returns a fully-formed risk-modifier payload. Never raises.
    """
    if not ENABLED:
        return _disabled()

    now = time.time()
    cached = _cache.get(mint)
    if cached and (now - cached[0]) < _CACHE_TTL_S:
        return cached[1]

    if not HELIUS_API_KEY:
        return _skipped("no_helius_key")

    txs = _fetch_swap_tape(mint, TX_WINDOW)
    if not txs:
        payload = _skipped("no_swaps_found", txs_inspected=0)
        _cache[mint] = (now, payload)
        return payload

    # Tape-level pool identification: any wallet that appears as a mint
    # counterparty (sender OR receiver of MINT) in ≥ POOL_MIN_HITS txs
    # is treated as a pool/AMM and excluded from user classification.
    # In a healthy tape the AMM vault is on EVERY mint transfer, so this
    # cleanly separates the implicit-counterparty wallet from retail
    # buyers/sellers (who typically appear in 1–2 txs each).
    counterparty_hits: Dict[str, int] = {}
    for tx in txs:
        wallets_in_tx: Set[str] = set()
        for t in tx.get("tokenTransfers") or []:
            if t.get("mint") != mint:
                continue
            for k in ("fromUserAccount", "toUserAccount"):
                w = t.get(k)
                if w:
                    wallets_in_tx.add(w)
        for w in wallets_in_tx:
            counterparty_hits[w] = counterparty_hits.get(w, 0) + 1
    pools = {w for w, n in counterparty_hits.items() if n >= POOL_MIN_HITS}

    # Classify each transaction into a single buy/sell event (or drop).
    events: List[Dict[str, Any]] = []
    for tx in txs:
        ev = _classify_swap(tx, mint, pools=pools)
        if ev is not None:
            events.append(ev)
    txs_inspected = len(events)

    if txs_inspected == 0:
        payload = _skipped("no_clean_swaps", txs_inspected=0)
        _cache[mint] = (now, payload)
        return payload

    incidents = _detect_sandwiches(events)
    attackers = sorted({inc["attacker"] for inc in incidents})

    if len(incidents) >= FAIL_COUNT:
        band = "FAIL"
    elif len(incidents) >= WARN_COUNT:
        band = "WARN"
    else:
        band = "PASS"

    sample = None
    if incidents:
        # Pick the FIRST incident (chronologically) as the sample so
        # callers can show a representative pinch in their UI.
        inc = incidents[0]
        sample = {
            "attacker":  inc["attacker"],
            "victim":    inc["victim"],
            "slot_buy":  inc["slot_buy"],
            "slot_sell": inc["slot_sell"],
        }

    payload = _result(
        band=band,
        incidents=len(incidents),
        txs_inspected=txs_inspected,
        attackers=attackers,
        sample=sample,
    )
    _cache[mint] = (now, payload)
    return payload


# ─── Internals exposed for tests ────────────────────────────────────────────

__all__ = [
    "ENABLED",
    "analyze",
    "_disabled",
    "_skipped",
    "_result",
    "_classify_swap",
    "_detect_sandwiches",
    "_fetch_swap_tape",
]
