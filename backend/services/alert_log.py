"""SQLite-backed alert log for the Watchlist Signals bot.

Every outbound Telegram alert is recorded here with a unique UUID so the
user can journal trade outcomes against the exact alert that prompted them.
We deliberately keep the schema simple and indexed only on the columns we
query — this is a journal, not a query engine.

Schema (table `alerts`):
    id              TEXT PRIMARY KEY     -- uuid4 hex, embedded in the
                                            Telegram message footer
    mint            TEXT NOT NULL
    ticker          TEXT
    trigger_type    TEXT NOT NULL        -- 'fib_entry' | 'bleed_bleeding'
                                          | 'bleed_critical' | 'bleed_dead'
    severity        TEXT NOT NULL        -- 'push' | 'silent'
    payload_json    TEXT NOT NULL        -- the full schema-validated payload
                                          we attempted to send
    ts              REAL NOT NULL        -- unix seconds when we sent
    sent_ok         INTEGER NOT NULL     -- 1 on Telegram 200 OK, else 0
    telegram_msg_id INTEGER              -- nullable; filled on success
    error           TEXT                 -- nullable; filled on failure

Indexes:
    (mint, ts DESC)   -- journal-by-mint lookups
    (ts DESC)         -- recent-alerts feed for the UI drawer
"""
from __future__ import annotations

import json
import logging
import os
import sqlite3
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional

log = logging.getLogger("rugscan.alert_log")

DATA_DIR = Path(
    os.environ.get(
        "RUGSCAN_DATA_DIR",
        str(Path(__file__).resolve().parent.parent / "data"),
    )
)
DB_PATH = DATA_DIR / "alerts.db"

# We open one connection per thread and serialize writes via a module lock.
# At our scale (~tens of writes/min, single FastAPI process), this is more
# than enough. Switch to aiosqlite if the watcher ever moves to a separate
# process.
_local = threading.local()
_write_lock = threading.Lock()


def _conn() -> sqlite3.Connection:
    c = getattr(_local, "conn", None)
    if c is None:
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        c = sqlite3.connect(
            str(DB_PATH),
            check_same_thread=False,
            isolation_level=None,  # autocommit; we manage transactions explicitly
        )
        c.execute("PRAGMA journal_mode=WAL")
        c.execute("PRAGMA synchronous=NORMAL")
        c.row_factory = sqlite3.Row
        _local.conn = c
    return c


def init_db() -> None:
    """Create the table + indexes if they don't exist. Idempotent."""
    with _write_lock:
        c = _conn()
        c.execute(
            """
            CREATE TABLE IF NOT EXISTS alerts (
                id              TEXT PRIMARY KEY,
                mint            TEXT NOT NULL,
                ticker          TEXT,
                trigger_type    TEXT NOT NULL,
                severity        TEXT NOT NULL,
                payload_json    TEXT NOT NULL,
                ts              REAL NOT NULL,
                sent_ok         INTEGER NOT NULL,
                telegram_msg_id INTEGER,
                error           TEXT
            )
            """
        )
        c.execute("CREATE INDEX IF NOT EXISTS idx_alerts_mint_ts ON alerts(mint, ts DESC)")
        c.execute("CREATE INDEX IF NOT EXISTS idx_alerts_ts ON alerts(ts DESC)")


def new_alert_id() -> str:
    """Return a short, copy-paste-friendly unique ID."""
    return uuid.uuid4().hex[:12]


def record(
    *,
    alert_id: str,
    mint: str,
    ticker: Optional[str],
    trigger_type: str,
    severity: str,
    payload: Dict[str, Any],
    sent_ok: bool,
    telegram_msg_id: Optional[int] = None,
    error: Optional[str] = None,
) -> None:
    """Insert one row. Never raises — alert logging must not break the
    alert pipeline itself."""
    try:
        with _write_lock:
            c = _conn()
            c.execute(
                """
                INSERT INTO alerts (
                    id, mint, ticker, trigger_type, severity,
                    payload_json, ts, sent_ok, telegram_msg_id, error
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    alert_id,
                    mint,
                    ticker,
                    trigger_type,
                    severity,
                    json.dumps(payload, default=str),
                    time.time(),
                    1 if sent_ok else 0,
                    telegram_msg_id,
                    error,
                ),
            )
    except Exception as exc:
        log.warning("alert_log record failed: %s", exc)


def recent(limit: int = 50, mint: Optional[str] = None) -> List[Dict[str, Any]]:
    """Return the latest N alerts, newest first. Optional mint filter."""
    try:
        c = _conn()
        if mint:
            rows = c.execute(
                "SELECT * FROM alerts WHERE mint = ? ORDER BY ts DESC LIMIT ?",
                (mint, int(limit)),
            ).fetchall()
        else:
            rows = c.execute(
                "SELECT * FROM alerts ORDER BY ts DESC LIMIT ?",
                (int(limit),),
            ).fetchall()
    except Exception as exc:
        log.warning("alert_log recent failed: %s", exc)
        return []
    out: List[Dict[str, Any]] = []
    for r in rows:
        d = dict(r)
        # Re-parse the payload so the frontend doesn't have to.
        try:
            d["payload"] = json.loads(d.pop("payload_json"))
        except Exception:
            d["payload"] = None
            d.pop("payload_json", None)
        out.append(d)
    return out


def get(alert_id: str) -> Optional[Dict[str, Any]]:
    """Fetch one row by ID. Used by the inline-button callback handler so we
    can look up which mint a snooze/mute button was tied to."""
    try:
        c = _conn()
        row = c.execute(
            "SELECT * FROM alerts WHERE id = ?", (alert_id,)
        ).fetchone()
    except Exception as exc:
        log.warning("alert_log get failed: %s", exc)
        return None
    if not row:
        return None
    d = dict(row)
    try:
        d["payload"] = json.loads(d.pop("payload_json"))
    except Exception:
        d["payload"] = None
        d.pop("payload_json", None)
    return d
