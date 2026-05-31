"""
cmss.py — F3 CMSS (Copycat Mint Similarity Score) — ported from solscanner/copycat.js

Detects tokens whose name/symbol mimics:
  (a) currently trending / boosted Solana tokens on DexScreener
  (b) tokens recently alerted by the solscanner pipeline (read from the
      shared digest SQLite DB, when available)

String distance: Levenshtein <= LEV_MAX OR Jaro-Winkler >= JW_MIN.

Public payload shape (matches the other rugscan risk modifiers):
    {
        "enabled": bool,
        "ok": bool,
        "band": "PASS" | "WARN" | "FAIL" | None,
        "penalty": int,
        "skipped_reason": str,
        "details": {
            "candidate":      {"name": str, "symbol": str},
            "matched":        {"name": str, "symbol": str, "source": str} | None,
            "trending_size": int,
            "history_size":  int,
            "method":        "levenshtein" | "jaro_winkler" | None,
            "score":         number | None,
        },
    }

Default: ENABLED. Manual scans only — there's no auto-alert spam risk.
"""

from __future__ import annotations

import logging
import os
import sqlite3
import time
from contextlib import contextmanager
from typing import Any, Dict, Iterable, List, Optional, Tuple

import httpx

log = logging.getLogger(__name__)


# ─── Config (env) ───────────────────────────────────────────────────────────

# Default ON in rugscan (manual scan path, no spam risk). Override with
# CMSS_ENABLED=false to disable.
ENABLED: bool = str(os.environ.get("CMSS_ENABLED", "true")).lower() == "true"

LEV_MAX: int = int(os.environ.get("CMSS_LEV_MAX", "2"))
JW_MIN: float = float(os.environ.get("CMSS_JW_MIN", "0.85"))
MIN_NAME_LEN: int = int(os.environ.get("CMSS_MIN_NAME_LEN", "4"))

TRENDING_TTL_S: int = int(os.environ.get("CMSS_TRENDING_TTL_MIN", "10")) * 60

# Penalty values when a copycat is detected. Solscanner FAILs and filters
# the alert; in rugscan we apply a modifier penalty so the safety score
# absorbs the signal without nuking the report.
PENALTY_FAIL: int = int(os.environ.get("CMSS_PENALTY_FAIL", "10"))
PENALTY_WARN: int = int(os.environ.get("CMSS_PENALTY_WARN", "5"))

# Shared digest DB path. When set and readable, CMSS will also compare the
# candidate against the names/symbols of the last N alerts recorded by the
# solscanner pipeline. When unset or unreadable, the trending-list path
# still runs.
DIGEST_DB_PATH: str = os.environ.get(
    "CMSS_DIGEST_DB_PATH",
    "/home/agencyboldsights/scanners/digest/data/digest.db",
)
DIGEST_HISTORY_WINDOW_H: int = int(os.environ.get("CMSS_DIGEST_WINDOW_H", "48"))
DIGEST_HISTORY_LIMIT: int = int(os.environ.get("CMSS_DIGEST_LIMIT", "200"))

# DexScreener endpoints
BOOSTS_URL: str = "https://api.dexscreener.com/token-boosts/top/v1"
TOKENS_URL: str = "https://api.dexscreener.com/tokens/v1/solana"
HTTP_TIMEOUT_S: float = float(os.environ.get("CMSS_HTTP_TIMEOUT_S", "10"))


# ─── String-distance helpers ────────────────────────────────────────────────


def normalize(s: Optional[str]) -> str:
    """Lowercase + strip non-alphanumerics (matches solscanner/copycat.js)."""
    if s is None:
        return ""
    out = []
    for ch in str(s).lower():
        if ch.isalnum():
            out.append(ch)
    return "".join(out)


def levenshtein(a: str, b: str) -> int:
    """Classical Levenshtein edit distance, O(n*m) time, O(min) space."""
    if a == b:
        return 0
    if not a:
        return len(b)
    if not b:
        return len(a)
    if len(a) > len(b):
        a, b = b, a

    prev = list(range(len(a) + 1))
    for j in range(1, len(b) + 1):
        prev_diag = prev[0]
        prev[0] = j
        for i in range(1, len(a) + 1):
            tmp = prev[i]
            if a[i - 1] == b[j - 1]:
                prev[i] = prev_diag
            else:
                prev[i] = 1 + min(prev[i - 1], prev[i], prev_diag)
            prev_diag = tmp
    return prev[len(a)]


def jaro(a: str, b: str) -> float:
    if a == b:
        return 1.0
    if not a or not b:
        return 0.0

    match_window = max(0, max(len(a), len(b)) // 2 - 1)
    a_matches = [False] * len(a)
    b_matches = [False] * len(b)

    matches = 0
    for i in range(len(a)):
        start = max(0, i - match_window)
        end = min(i + match_window + 1, len(b))
        for j in range(start, end):
            if b_matches[j]:
                continue
            if a[i] != b[j]:
                continue
            a_matches[i] = True
            b_matches[j] = True
            matches += 1
            break
    if matches == 0:
        return 0.0

    transpositions = 0
    k = 0
    for i in range(len(a)):
        if not a_matches[i]:
            continue
        while not b_matches[k]:
            k += 1
        if a[i] != b[k]:
            transpositions += 1
        k += 1
    transpositions /= 2

    return (
        matches / len(a)
        + matches / len(b)
        + (matches - transpositions) / matches
    ) / 3


def jaro_winkler(a: str, b: str, p: float = 0.1) -> float:
    j = jaro(a, b)
    if j == 0.0:
        return 0.0
    prefix = 0
    max_prefix = min(4, len(a), len(b))
    for i in range(max_prefix):
        if a[i] == b[i]:
            prefix += 1
        else:
            break
    return j + prefix * p * (1.0 - j)


def looks_like_copycat(
    candidate: Optional[str], reference: Optional[str]
) -> Tuple[bool, Optional[str], Optional[float]]:
    """Return (is_copycat, method, score). method is 'levenshtein' or
    'jaro_winkler' when a hit fires; score is the edit distance for
    Levenshtein or the JW similarity for Jaro-Winkler."""
    a = normalize(candidate)
    b = normalize(reference)
    if not a or not b:
        return False, None, None
    if a == b:
        # Exact match (after normalisation) is NOT a copycat — legit
        # re-listings of the same token shouldn't be flagged.
        return False, None, None
    if len(a) < MIN_NAME_LEN or len(b) < MIN_NAME_LEN:
        return False, None, None

    lev = levenshtein(a, b)
    if lev <= LEV_MAX:
        return True, "levenshtein", float(lev)
    jw = jaro_winkler(a, b)
    if jw >= JW_MIN:
        return True, "jaro_winkler", round(jw, 4)
    return False, None, None


# ─── Trending list cache ────────────────────────────────────────────────────


_trending_cache: Optional[Tuple[float, List[Dict[str, str]]]] = None


def _set_trending_cache_for_tests(entries: Iterable[Dict[str, str]]) -> None:
    global _trending_cache
    _trending_cache = (time.time(), list(entries))


def clear_cache_for_tests() -> None:
    global _trending_cache
    _trending_cache = None


def _fetch_trending_list() -> List[Dict[str, str]]:
    """Fetch DexScreener Solana boosted tokens, hydrate name/symbol.
    Returns deduped [{name, symbol}, …]; [] on any error."""
    try:
        with httpx.Client(timeout=HTTP_TIMEOUT_S) as client:
            r = client.get(BOOSTS_URL)
            r.raise_for_status()
            boosts = r.json() or []
            if not isinstance(boosts, list):
                return []
            addrs: List[str] = []
            seen_addrs = set()
            for b in boosts:
                if not isinstance(b, dict):
                    continue
                if b.get("chainId") != "solana":
                    continue
                addr = b.get("tokenAddress")
                if not addr or addr in seen_addrs:
                    continue
                seen_addrs.add(addr)
                addrs.append(addr)
                if len(addrs) >= 30:  # DexScreener tokens endpoint cap
                    break
            if not addrs:
                return []

            r2 = client.get(f"{TOKENS_URL}/{','.join(addrs)}")
            r2.raise_for_status()
            pairs = r2.json() or []
            if not isinstance(pairs, list):
                return []

            out: List[Dict[str, str]] = []
            seen_keys = set()
            for p in pairs:
                if not isinstance(p, dict):
                    continue
                bt = p.get("baseToken") or {}
                name = bt.get("name") or ""
                symbol = bt.get("symbol") or ""
                if not name and not symbol:
                    continue
                key = f"{normalize(name)}|{normalize(symbol)}"
                if key in seen_keys:
                    continue
                seen_keys.add(key)
                out.append({"name": name, "symbol": symbol})
            return out
    except Exception as e:  # noqa: BLE001 — soft-fail
        log.warning("[CMSS] trending fetch failed: %s", e)
        return []


def _get_trending_list() -> List[Dict[str, str]]:
    """Return cached trending list, refreshing if stale."""
    global _trending_cache
    now = time.time()
    if _trending_cache and (now - _trending_cache[0]) < TRENDING_TTL_S:
        return _trending_cache[1]
    fresh = _fetch_trending_list()
    if fresh:
        _trending_cache = (now, fresh)
        return fresh
    # Soft-fail: keep stale cache if we have one.
    return _trending_cache[1] if _trending_cache else []


# ─── Digest DB history ──────────────────────────────────────────────────────


@contextmanager
def _digest_conn():
    """Read-only connection to the shared digest SQLite DB.
    Yields (conn) or raises if the file does not exist."""
    if not DIGEST_DB_PATH or not os.path.exists(DIGEST_DB_PATH):
        raise FileNotFoundError(DIGEST_DB_PATH)
    # uri=True + mode=ro avoids any accidental write or schema migration.
    con = sqlite3.connect(
        f"file:{DIGEST_DB_PATH}?mode=ro", uri=True, timeout=3.0
    )
    try:
        con.row_factory = sqlite3.Row
        yield con
    finally:
        con.close()


def _fetch_recent_alert_names() -> List[Dict[str, str]]:
    """Read the most recent solscanner-alert name/symbol pairs from the
    digest DB. Soft-fails to [] if the DB is missing or schema differs."""
    cutoff = int(time.time()) - DIGEST_HISTORY_WINDOW_H * 3600
    try:
        with _digest_conn() as con:
            # The digest service stores alerts in an `alerts` table with
            # at minimum (id, token_address, name, symbol, alerted_at).
            # We probe defensively: if the schema differs we just return
            # an empty list and the trending check still runs.
            cur = con.execute(
                """
                SELECT name, symbol
                FROM alerts
                WHERE alerted_at >= ?
                ORDER BY alerted_at DESC
                LIMIT ?
                """,
                (cutoff, DIGEST_HISTORY_LIMIT),
            )
            rows = cur.fetchall()
    except FileNotFoundError:
        return []
    except sqlite3.OperationalError as e:
        # Schema mismatch / table missing — soft-fail.
        log.info("[CMSS] digest schema probe failed: %s", e)
        return []
    except Exception as e:  # noqa: BLE001
        log.warning("[CMSS] digest read error: %s", e)
        return []

    seen = set()
    out: List[Dict[str, str]] = []
    for r in rows:
        name = r["name"] or ""
        symbol = r["symbol"] or ""
        if not name and not symbol:
            continue
        key = f"{normalize(name)}|{normalize(symbol)}"
        if key in seen:
            continue
        seen.add(key)
        out.append({"name": name, "symbol": symbol})
    return out


# ─── Public payload helpers ─────────────────────────────────────────────────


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


def _hit(
    band: str,
    candidate: Dict[str, str],
    matched: Dict[str, str],
    source: str,
    method: str,
    score: float,
    trending_size: int,
    history_size: int,
) -> Dict[str, Any]:
    penalty = PENALTY_FAIL if band == "FAIL" else PENALTY_WARN if band == "WARN" else 0
    return {
        "enabled": True,
        "ok": band == "PASS",
        "band": band,
        "penalty": penalty,
        "skipped_reason": "",
        "details": {
            "candidate": candidate,
            "matched": {**matched, "source": source},
            "method": method,
            "score": score,
            "trending_size": trending_size,
            "history_size": history_size,
        },
    }


def _pass(
    candidate: Dict[str, str], trending_size: int, history_size: int
) -> Dict[str, Any]:
    return {
        "enabled": True,
        "ok": True,
        "band": "PASS",
        "penalty": 0,
        "skipped_reason": "",
        "details": {
            "candidate": candidate,
            "matched": None,
            "method": None,
            "score": None,
            "trending_size": trending_size,
            "history_size": history_size,
        },
    }


# ─── Main entrypoint ────────────────────────────────────────────────────────


def analyze(
    mint: str,
    name: Optional[str] = None,
    symbol: Optional[str] = None,
) -> Dict[str, Any]:
    """Run CMSS for a single mint. Always returns the canonical payload
    dict; never raises.

    Callers (scanner.py) should pass the resolved name/symbol from
    Jupiter / metadata. If both are None we skip with a clear reason.
    """
    if not ENABLED:
        return _disabled()

    candidate = {"name": name or "", "symbol": symbol or ""}
    if not name and not symbol:
        return _skipped("no_name_symbol", candidate=candidate)

    # 1) Trending / boosted DexScreener list
    trending = _get_trending_list()
    for ref in trending:
        hit_n, method_n, score_n = looks_like_copycat(name, ref.get("name"))
        if hit_n:
            return _hit(
                "FAIL", candidate, ref, "dexscreener_boosts",
                method_n, score_n, len(trending), 0,
            )
        hit_s, method_s, score_s = looks_like_copycat(symbol, ref.get("symbol"))
        if hit_s:
            return _hit(
                "FAIL", candidate, ref, "dexscreener_boosts",
                method_s, score_s, len(trending), 0,
            )

    # 2) Recent alerts from the shared digest DB
    history = _fetch_recent_alert_names()
    for ref in history:
        hit_n, method_n, score_n = looks_like_copycat(name, ref.get("name"))
        if hit_n:
            return _hit(
                "WARN", candidate, ref, "digest_recent_alerts",
                method_n, score_n, len(trending), len(history),
            )
        hit_s, method_s, score_s = looks_like_copycat(symbol, ref.get("symbol"))
        if hit_s:
            return _hit(
                "WARN", candidate, ref, "digest_recent_alerts",
                method_s, score_s, len(trending), len(history),
            )

    return _pass(candidate, len(trending), len(history))
