"""Optional short-TTL result cache (SQLite).

Phase 1 status: STUB. The live API currently uses the in-process dict caches
in ``server.py`` (``CACHE_TTL`` / ``BUNDLE_CACHE_TTL``); this module exists so
a durable, cross-process cache can be dropped in later without touching call
sites. It is intentionally dependency-free (stdlib ``sqlite3`` only) and is
NOT wired into the request path yet.

Keys are ``"{chain}:{token}"`` so cached scans never collide across chains.
"""
from __future__ import annotations

import json
import os
import sqlite3
import time
from typing import Any, Dict, Optional

_DB_PATH = os.environ.get("SCAN_CACHE_DB", "/tmp/rugscan_cache.sqlite")
_DEFAULT_TTL = int(os.environ.get("CACHE_TTL_SECONDS", "60"))


def _connect() -> sqlite3.Connection:
    conn = sqlite3.connect(_DB_PATH)
    conn.execute(
        "CREATE TABLE IF NOT EXISTS scan_cache ("
        "  key TEXT PRIMARY KEY,"
        "  ts REAL NOT NULL,"
        "  payload TEXT NOT NULL"
        ")"
    )
    return conn


def cache_key(chain: str, token: str) -> str:
    return f"{chain}:{token}"


def get(chain: str, token: str, ttl: int = _DEFAULT_TTL) -> Optional[Dict[str, Any]]:
    """Return a cached scan payload if present and fresh, else None."""
    key = cache_key(chain, token)
    try:
        conn = _connect()
        row = conn.execute(
            "SELECT ts, payload FROM scan_cache WHERE key = ?", (key,)
        ).fetchone()
        conn.close()
    except Exception:
        return None
    if not row:
        return None
    ts, payload = row
    if time.time() - ts > ttl:
        return None
    try:
        return json.loads(payload)
    except Exception:
        return None


def set(chain: str, token: str, payload: Dict[str, Any]) -> None:
    """Store a scan payload. Best-effort; failures are swallowed."""
    key = cache_key(chain, token)
    try:
        conn = _connect()
        conn.execute(
            "INSERT OR REPLACE INTO scan_cache (key, ts, payload) VALUES (?, ?, ?)",
            (key, time.time(), json.dumps(payload, default=str)),
        )
        conn.commit()
        conn.close()
    except Exception:
        pass
