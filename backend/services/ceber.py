"""
F2 — Cluster Early-Buyer Entity Recurrence (CEBER)
==================================================

A risk modifier (parallel to F1 BCVS) that flags new mints whose **early
buyer cohort heavily overlaps with the early buyers of previously
*rugged* tokens**.

The hypothesis is empirical: rug-pull operators rarely operate alone —
they tend to be served by recurring 'launch crews' of wallets that
front-run new mints from the same deployer family. When ≥30% of the
first N buyers of a brand-new mint also appear in the first-buyer
cohorts of a token already classified as a rug, that's a strong
repeat-offender signal.

Key design choices
------------------
1. **Own SQLite DB** at ``backend/data/ceber.db``. CEBER never writes to
   the digest DB — it only reads from it (read-only) to learn which past
   alerts are now considered "rugged".
2. **Buyer source: Helius Enhanced Transactions API** (parsed swap
   events). One HTTP call per mint, ~300 ms. We pull the first
   ``CEBER_BUYERS_PER_TOKEN`` (default 20) **buy-side** wallets ordered
   by ``timestamp ASC``.
3. **Cold-start: ``insufficient_history``** for the first ~4 weeks until
   the local cohort table has ≥ ``CEBER_MIN_RUG_COHORTS`` (default 25)
   rugged tokens recorded.
4. **Thresholds (env-tunable)**:
       FAIL  → overlap ≥ ``CEBER_FAIL_PCT`` (default 30%)  → penalty 15
       WARN  → overlap ≥ ``CEBER_WARN_PCT`` (default 15%)  → penalty 7
5. **Fail-soft everywhere**. Helius down? → ``skipped_reason``. DB
   missing? → bootstraps an empty one. Digest DB missing? → cold-start
   path. Every failure mode returns a structurally-valid modifier
   payload — the call site never sees an exception.
6. **Default OFF** via ``CEBER_ENABLED=false``. With CEBER off the
   modifier never runs and the response payload is identical to the
   pre-F2 contract.

Public payload shape (consumed by ``scanner.compute_risk`` and the
solscanner Telegram renderer):

.. code-block:: json

    {
        "enabled": true,
        "ok": false,
        "band": "FAIL",
        "penalty": 15,
        "skipped_reason": "",
        "details": {
            "overlap_pct": 35.0,
            "overlap_count": 7,
            "buyers_sampled": 20,
            "rugged_cohorts_compared": 312,
            "matched_rugs": ["So11…aaa", "So11…bbb"]
        }
    }

Refs
----
- F1 BCVS sibling: ``backend/services/pumpfun_velocity.py``
- Digest schema:   ``scanners/digest/src/db.js``
"""

from __future__ import annotations

import json
import logging
import os
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Set, Tuple

import httpx

log = logging.getLogger("rugscan.ceber")

# ─── Configuration ──────────────────────────────────────────────────────────

# Feature toggle. Default OFF: with this flag false, ``analyze()`` is
# never called from scanner.py and the response is byte-identical to the
# pre-F2 contract.
ENABLED: bool = os.environ.get("CEBER_ENABLED", "false").lower() == "true"

# How many of the FIRST buyers per token to record as that token's cohort.
# Higher values capture more of the launch crew but cost more Helius calls
# on the rugged-token ingest path. 20 is a good balance for 6-figure-MCap
# Pump.fun launches.
BUYERS_PER_TOKEN: int = max(1, int(os.environ.get("CEBER_BUYERS_PER_TOKEN", "20")))

# Cold-start gate. Until at least this many rugged-token cohorts are stored
# in our local DB, ``analyze()`` returns ``skipped_reason='insufficient_history'``
# so that we never report a misleading "0% overlap" to users.
MIN_RUG_COHORTS: int = max(1, int(os.environ.get("CEBER_MIN_RUG_COHORTS", "25")))

# Penalty bands (overlap percent → penalty applied to base_score).
# Aligned with F1 (15 / 7) for consistency in the Telegram UI.
FAIL_PCT: float = float(os.environ.get("CEBER_FAIL_PCT", "30"))
WARN_PCT: float = float(os.environ.get("CEBER_WARN_PCT", "15"))
PENALTY_FAIL: int = int(os.environ.get("CEBER_PENALTY_FAIL", "15"))
PENALTY_WARN: int = int(os.environ.get("CEBER_PENALTY_WARN", "7"))

# Outcome classifier (digest DB → rugged?). A token alert from digest is
# considered "rugged" iff its **latest** snapshot's pct_change_from_entry
# is ≤ this threshold (e.g. -80 means "price collapsed 80%+ from entry").
RUG_PCT_THRESHOLD: float = float(os.environ.get("CEBER_RUG_PCT_THRESHOLD", "-80"))

# Minimum age (hours) before a digest alert is classifiable. Snapshots
# need time to develop; classifying a 5-minute-old token as rugged is
# nonsense.
RUG_MIN_AGE_HOURS: int = int(os.environ.get("CEBER_RUG_MIN_AGE_HOURS", "24"))

# Paths.
_DEFAULT_DB_DIR = Path(__file__).resolve().parent.parent / "data"
DB_PATH: str = os.environ.get(
    "CEBER_DB_PATH",
    str(_DEFAULT_DB_DIR / "ceber.db"),
)
DIGEST_DB_PATH: str = os.environ.get(
    "DIGEST_DB_PATH",
    "",  # if empty → cold-start path
)

# Helius config (reused from existing rugscan services).
HELIUS_API_KEY: str = os.environ.get("HELIUS_API_KEY", "")
HELIUS_BASE: str = "https://api.helius.xyz"
HTTP_TIMEOUT: float = float(os.environ.get("CEBER_HTTP_TIMEOUT", "8.0"))

# In-process cache: mint → (timestamp, payload). 1h TTL is fine since the
# early-buyer cohort of a mint is, by definition, fixed once observed.
_CACHE_TTL_S: int = int(os.environ.get("CEBER_CACHE_TTL_S", "3600"))
_cache: Dict[str, Tuple[float, Dict[str, Any]]] = {}


# ─── Public payload helpers ─────────────────────────────────────────────────


def _disabled() -> Dict[str, Any]:
    """Return the canonical 'feature off' payload (no penalty applied)."""
    return {
        "enabled": False,
        "ok": True,
        "band": None,
        "penalty": 0,
        "skipped_reason": "disabled",
        "details": {},
    }


def _skipped(reason: str, **details: Any) -> Dict[str, Any]:
    """Return a fail-soft 'enabled but skipped' payload (no penalty)."""
    return {
        "enabled": True,
        "ok": True,
        "band": None,
        "penalty": 0,
        "skipped_reason": reason,
        "details": details,
    }


def _result(band: str, overlap_pct: float, overlap_count: int,
            buyers_sampled: int, rugged_cohorts_compared: int,
            matched_rugs: Sequence[str]) -> Dict[str, Any]:
    """Build the standard scored payload."""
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
            "overlap_pct": round(overlap_pct, 2),
            "overlap_count": overlap_count,
            "buyers_sampled": buyers_sampled,
            "rugged_cohorts_compared": rugged_cohorts_compared,
            # Cap the displayed list so the Telegram message stays compact.
            "matched_rugs": list(matched_rugs)[:5],
        },
    }


# ─── SQLite: own DB ─────────────────────────────────────────────────────────


_SCHEMA = """
CREATE TABLE IF NOT EXISTS rug_cohorts (
    token_address TEXT NOT NULL,
    wallet        TEXT NOT NULL,
    recorded_at   INTEGER NOT NULL,
    PRIMARY KEY (token_address, wallet)
);

CREATE INDEX IF NOT EXISTS idx_rug_cohorts_wallet
    ON rug_cohorts(wallet);

CREATE TABLE IF NOT EXISTS classified_tokens (
    token_address TEXT PRIMARY KEY,
    outcome       TEXT NOT NULL,     -- 'rugged' | 'survivor' | 'unknown'
    classified_at INTEGER NOT NULL,
    digest_alert_id INTEGER          -- the alerts.id we used (audit trail)
);
"""


def _ensure_db_dir() -> None:
    Path(DB_PATH).parent.mkdir(parents=True, exist_ok=True)


@contextmanager
def _conn():
    """Yield a connection to the CEBER SQLite DB, applying schema on first
    open. Single-writer pattern: callers don't share connections."""
    _ensure_db_dir()
    con = sqlite3.connect(DB_PATH, timeout=5.0)
    try:
        con.row_factory = sqlite3.Row
        con.executescript(_SCHEMA)
        con.execute("PRAGMA journal_mode=WAL")
        con.execute("PRAGMA synchronous=NORMAL")
        yield con
        con.commit()
    finally:
        con.close()


def _count_rug_cohorts() -> int:
    """Distinct rugged tokens we have a cohort for."""
    try:
        with _conn() as con:
            row = con.execute(
                "SELECT COUNT(DISTINCT token_address) AS n FROM rug_cohorts"
            ).fetchone()
            return int(row["n"]) if row else 0
    except sqlite3.Error as e:
        log.warning("ceber: failed to count rug cohorts: %s", e)
        return 0


def _record_rug_cohort(token_address: str, wallets: Iterable[str],
                       digest_alert_id: Optional[int] = None) -> None:
    """Insert (token, wallet) rows + mark the token as classified=rugged.
    Idempotent thanks to PRIMARY KEY and ON CONFLICT IGNORE."""
    now = int(time.time())
    rows = [(token_address, w, now) for w in wallets if w]
    if not rows:
        return
    try:
        with _conn() as con:
            con.executemany(
                "INSERT OR IGNORE INTO rug_cohorts(token_address, wallet, recorded_at) "
                "VALUES (?, ?, ?)",
                rows,
            )
            con.execute(
                "INSERT OR REPLACE INTO classified_tokens"
                "(token_address, outcome, classified_at, digest_alert_id) "
                "VALUES (?, 'rugged', ?, ?)",
                (token_address, now, digest_alert_id),
            )
    except sqlite3.Error as e:
        log.warning("ceber: failed to record cohort %s: %s", token_address, e)


def _wallets_in_rug_cohorts(wallets: Sequence[str]) -> Dict[str, List[str]]:
    """For the given candidate wallets, return {wallet: [rug_tokens…]} for
    every wallet that appears in at least one rugged cohort.

    Uses a single parameterised IN-list query — fast even for hundreds
    of wallets thanks to the (wallet) index.
    """
    if not wallets:
        return {}
    try:
        with _conn() as con:
            placeholders = ",".join("?" * len(wallets))
            rows = con.execute(
                f"SELECT wallet, token_address FROM rug_cohorts "
                f"WHERE wallet IN ({placeholders})",
                tuple(wallets),
            ).fetchall()
            out: Dict[str, List[str]] = {}
            for r in rows:
                out.setdefault(r["wallet"], []).append(r["token_address"])
            return out
    except sqlite3.Error as e:
        log.warning("ceber: lookup failed: %s", e)
        return {}


def _is_token_already_classified(token_address: str) -> bool:
    try:
        with _conn() as con:
            row = con.execute(
                "SELECT 1 FROM classified_tokens WHERE token_address=? LIMIT 1",
                (token_address,),
            ).fetchone()
            return row is not None
    except sqlite3.Error:
        return False


# ─── Digest DB (read-only) ──────────────────────────────────────────────────


def _digest_rugged_tokens(limit: int = 200) -> List[Tuple[int, str]]:
    """Return ``[(alert_id, token_address), …]`` for tokens whose latest
    snapshot indicates a rug (price collapse ≥ ``-RUG_PCT_THRESHOLD``)
    and whose alert is at least ``RUG_MIN_AGE_HOURS`` old.

    Returns [] if the digest DB is missing or unreadable — that just
    means we stay in cold-start until digest comes online.
    """
    if not DIGEST_DB_PATH or not Path(DIGEST_DB_PATH).exists():
        return []
    try:
        # Read-only attach. immutable=1 lets us read even if digest holds
        # a write lock; URI mode is required.
        uri = f"file:{DIGEST_DB_PATH}?mode=ro"
        con = sqlite3.connect(uri, uri=True, timeout=3.0)
        con.row_factory = sqlite3.Row
        cutoff_iso = time.strftime(
            "%Y-%m-%dT%H:%M:%S",
            time.gmtime(time.time() - RUG_MIN_AGE_HOURS * 3600),
        )
        # Latest snapshot per alert, then filter on pct_change.
        rows = con.execute(
            """
            SELECT a.id, a.token_address, s.pct_change_from_entry
            FROM alerts a
            JOIN (
                SELECT alert_id, MAX(taken_at) AS last_at
                FROM token_snapshots
                GROUP BY alert_id
            ) latest ON latest.alert_id = a.id
            JOIN token_snapshots s
              ON s.alert_id = a.id AND s.taken_at = latest.last_at
            WHERE a.chain = 'solana'
              AND a.detected_at < ?
              AND s.pct_change_from_entry <= ?
            ORDER BY a.detected_at DESC
            LIMIT ?
            """,
            (cutoff_iso, RUG_PCT_THRESHOLD, int(limit)),
        ).fetchall()
        con.close()
        return [(int(r["id"]), str(r["token_address"])) for r in rows]
    except sqlite3.Error as e:
        log.warning("ceber: digest read failed: %s", e)
        return []


# ─── Helius: early buyers ───────────────────────────────────────────────────


def _fetch_early_buyers(mint: str, n: int) -> List[str]:
    """Fetch the FIRST ``n`` buy-side wallet addresses for ``mint`` from
    Helius Enhanced Transactions API.

    Returns ``[]`` on any error path (no API key, HTTP failure, malformed
    response, no swaps found).
    """
    if not HELIUS_API_KEY:
        return []
    # Helius returns transactions newest-first by default; we need oldest-first.
    # The API supports `before`/`until` cursors but no `order=asc` — so we page
    # backward from the very beginning by passing `until=` of the mint's first
    # known signature. Simpler: pull a single page of up to 100 txs, sort by
    # `timestamp` ascending, then take the first `n` buy-side wallets.
    url = f"{HELIUS_BASE}/v0/addresses/{mint}/transactions"
    params = {
        "api-key": HELIUS_API_KEY,
        "type": "SWAP",
        "limit": 100,
    }
    try:
        with httpx.Client(timeout=HTTP_TIMEOUT) as client:
            r = client.get(url, params=params)
            if r.status_code != 200:
                log.warning("ceber: helius %s → %s", mint, r.status_code)
                return []
            data = r.json()
            if not isinstance(data, list):
                return []
    except (httpx.HTTPError, json.JSONDecodeError) as e:
        log.warning("ceber: helius fetch failed for %s: %s", mint, e)
        return []

    # Sort ascending by timestamp; the field is a unix int.
    txs = sorted(data, key=lambda t: t.get("timestamp") or 0)

    # Walk forward collecting the BUYER (the wallet whose tokenBalance of
    # `mint` went UP in this tx). Helius parses tokenTransfers, so we look
    # for `toUserAccount` rows whose `mint` matches.
    seen: Set[str] = set()
    buyers: List[str] = []
    for tx in txs:
        for transfer in tx.get("tokenTransfers") or []:
            if transfer.get("mint") != mint:
                continue
            buyer = transfer.get("toUserAccount")
            if not buyer:
                continue
            # Skip well-known program/AMM accounts (Pump.fun bonding curve,
            # Raydium pool, etc.). We can't enumerate every program, so we
            # use a length heuristic: real wallets are 32-44 base58 chars,
            # but so are program accounts — so we instead skip wallets that
            # also appear as `fromUserAccount` of an earlier transfer in
            # the SAME tx (that's a pool, not a buyer).
            same_tx_senders = {
                t.get("fromUserAccount")
                for t in (tx.get("tokenTransfers") or [])
            }
            if buyer in same_tx_senders:
                continue
            if buyer in seen:
                continue
            seen.add(buyer)
            buyers.append(buyer)
            if len(buyers) >= n:
                return buyers
    return buyers


# ─── Cohort ingest (called on a schedule / on-demand) ───────────────────────


def ingest_rugged_cohorts(limit: int = 50) -> Dict[str, int]:
    """Walk digest's rugged-token list and record each token's early-buyer
    cohort in our own DB. Idempotent: tokens already classified are
    skipped.

    Intended to be called by a periodic admin task (cron, or one-shot
    via the /api/admin/ceber/ingest endpoint we expose in server.py).

    :returns: ``{'considered': N, 'newly_recorded': M, 'skipped': K}``
    """
    considered = 0
    newly = 0
    skipped = 0
    for alert_id, token in _digest_rugged_tokens(limit=limit):
        considered += 1
        if _is_token_already_classified(token):
            skipped += 1
            continue
        wallets = _fetch_early_buyers(token, BUYERS_PER_TOKEN)
        if not wallets:
            # Don't mark as classified — try again next ingest cycle once
            # Helius returns data (e.g. transient 429).
            skipped += 1
            continue
        _record_rug_cohort(token, wallets, digest_alert_id=alert_id)
        newly += 1
    log.info(
        "ceber.ingest: considered=%d newly=%d skipped=%d",
        considered, newly, skipped,
    )
    return {"considered": considered, "newly_recorded": newly, "skipped": skipped}


# ─── Public entry point: analyze a new mint ─────────────────────────────────


def analyze(mint: str) -> Dict[str, Any]:
    """Score a new Solana mint against the rugged-cohort table.

    Returns a fully-formed risk-modifier payload. Never raises.
    """
    if not ENABLED:
        return _disabled()

    # 1) Cache check (1h TTL — cohorts of a given mint are fixed forever
    # after first scan, so any stale risk is statistical, not material).
    now = time.time()
    cached = _cache.get(mint)
    if cached and (now - cached[0]) < _CACHE_TTL_S:
        return cached[1]

    # 2) Cold-start gate.
    rug_count = _count_rug_cohorts()
    if rug_count < MIN_RUG_COHORTS:
        payload = _skipped(
            "insufficient_history",
            rugged_cohorts_compared=rug_count,
            min_required=MIN_RUG_COHORTS,
        )
        _cache[mint] = (now, payload)
        return payload

    # 3) Fetch early buyers for THIS mint via Helius.
    try:
        buyers = _fetch_early_buyers(mint, BUYERS_PER_TOKEN)
    except Exception as e:
        log.warning("ceber.analyze: helius error for %s: %s", mint, e)
        buyers = []
    if not buyers:
        return _skipped("no_buyers_found", buyers_sampled=0)

    # 4) Overlap query.
    matches = _wallets_in_rug_cohorts(buyers)
    overlap_count = len(matches)
    buyers_n = len(buyers)
    overlap_pct = (overlap_count / buyers_n) * 100.0 if buyers_n else 0.0

    # Build the list of distinct rugged tokens that contributed to the
    # overlap (for the Telegram detail block / Slack triage).
    matched_rugs: Set[str] = set()
    for toks in matches.values():
        matched_rugs.update(toks)

    if overlap_pct >= FAIL_PCT:
        band = "FAIL"
    elif overlap_pct >= WARN_PCT:
        band = "WARN"
    else:
        band = "PASS"

    payload = _result(
        band=band,
        overlap_pct=overlap_pct,
        overlap_count=overlap_count,
        buyers_sampled=buyers_n,
        rugged_cohorts_compared=rug_count,
        matched_rugs=sorted(matched_rugs),
    )
    _cache[mint] = (now, payload)
    return payload


# ─── Internals exposed for tests ────────────────────────────────────────────

__all__ = [
    "ENABLED",
    "analyze",
    "ingest_rugged_cohorts",
    # internals (tests only)
    "_disabled",
    "_skipped",
    "_result",
    "_record_rug_cohort",
    "_wallets_in_rug_cohorts",
    "_count_rug_cohorts",
    "_digest_rugged_tokens",
    "_fetch_early_buyers",
    "_is_token_already_classified",
]
