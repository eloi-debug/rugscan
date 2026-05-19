"""SQLite-backed position tracker for the F2 Exit Signal Bot.

Schema (table `positions`):
    id                TEXT PRIMARY KEY     -- uuid4 hex[:12], FIFO order
                                              within a mint by entry_ts ASC
    mint              TEXT NOT NULL
    ticker            TEXT
    pair_address      TEXT                 -- DexScreener pair address;
                                              tracker uses this for price
                                              polling + chart deep links
    entry_price       REAL NOT NULL
    entry_ts          REAL NOT NULL
    size_sol          REAL NOT NULL
    thesis            TEXT                 -- optional free-text rationale
    fees_buffer_pct   REAL NOT NULL        -- round-trip fees baked into
                                              P&L calc for this position
    status            TEXT NOT NULL        -- 'open' | 'closed'
    exit_ts           REAL                 -- nullable; set on close
    exit_price        REAL                 -- nullable; set on close
    exit_reason       TEXT                 -- 'manual' | 'backstop' |
                                              'tracker_recommendation' | etc.
    pnl_pct_net       REAL                 -- realised net P&L on close
    triggers_fired    TEXT NOT NULL        -- JSON list of trigger ids that
                                              already fired for this position
                                              (used to enforce fire-once)

Indexes:
    (mint, status, entry_ts)   -- FIFO + per-mint cap queries
    (status, entry_ts DESC)    -- "open positions" feed for the tracker tick

Re-entry guard:
    Stored separately in `reentry_guards` table:
        mint               TEXT PRIMARY KEY
        guard_until_ts     REAL NOT NULL
        reason             TEXT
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

log = logging.getLogger("rugscan.positions_db")

DATA_DIR = Path(
    os.environ.get(
        "RUGSCAN_DATA_DIR",
        str(Path(__file__).resolve().parent.parent / "data"),
    )
)
# Co-located with alerts.db so a single backup picks up both.
DB_PATH = DATA_DIR / "positions.db"

_local = threading.local()
_write_lock = threading.Lock()


def _conn() -> sqlite3.Connection:
    c = getattr(_local, "conn", None)
    if c is None:
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        c = sqlite3.connect(
            str(DB_PATH),
            check_same_thread=False,
            isolation_level=None,
        )
        c.execute("PRAGMA journal_mode=WAL")
        c.execute("PRAGMA synchronous=NORMAL")
        c.row_factory = sqlite3.Row
        _local.conn = c
    return c


def init_db() -> None:
    """Create tables + indexes if absent. Idempotent."""
    with _write_lock:
        c = _conn()
        c.execute(
            """
            CREATE TABLE IF NOT EXISTS positions (
                id              TEXT PRIMARY KEY,
                mint            TEXT NOT NULL,
                ticker          TEXT,
                pair_address    TEXT,
                entry_price     REAL NOT NULL,
                entry_ts        REAL NOT NULL,
                size_sol        REAL NOT NULL,
                thesis          TEXT,
                fees_buffer_pct REAL NOT NULL,
                status          TEXT NOT NULL,
                exit_ts         REAL,
                exit_price      REAL,
                exit_reason     TEXT,
                pnl_pct_net     REAL,
                triggers_fired  TEXT NOT NULL
            )
            """
        )
        c.execute(
            "CREATE INDEX IF NOT EXISTS idx_positions_mint_status_ts "
            "ON positions(mint, status, entry_ts)"
        )
        c.execute(
            "CREATE INDEX IF NOT EXISTS idx_positions_status_ts "
            "ON positions(status, entry_ts DESC)"
        )
        c.execute(
            """
            CREATE TABLE IF NOT EXISTS reentry_guards (
                mint           TEXT PRIMARY KEY,
                guard_until_ts REAL NOT NULL,
                reason         TEXT
            )
            """
        )


def new_position_id() -> str:
    return uuid.uuid4().hex[:12]


# ---------------------------------------------------------------------------
# CRUD
# ---------------------------------------------------------------------------


def open_position(
    *,
    mint: str,
    ticker: Optional[str],
    entry_price: float,
    size_sol: float,
    thesis: Optional[str],
    fees_buffer_pct: float,
    pair_address: Optional[str] = None,
) -> Dict[str, Any]:
    """Insert a new open position. FIFO ordering within a mint comes from
    `entry_ts` (we use `time.time()` so two adds inside the same tick are
    distinguishable by nanosecond-level drift)."""
    pid = new_position_id()
    now = time.time()
    row = {
        "id": pid,
        "mint": mint,
        "ticker": ticker,
        "pair_address": pair_address,
        "entry_price": float(entry_price),
        "entry_ts": now,
        "size_sol": float(size_sol),
        "thesis": thesis,
        "fees_buffer_pct": float(fees_buffer_pct),
        "status": "open",
        "exit_ts": None,
        "exit_price": None,
        "exit_reason": None,
        "pnl_pct_net": None,
        "triggers_fired": "[]",
    }
    with _write_lock:
        c = _conn()
        c.execute(
            """
            INSERT INTO positions (
                id, mint, ticker, pair_address, entry_price, entry_ts,
                size_sol, thesis, fees_buffer_pct, status, exit_ts,
                exit_price, exit_reason, pnl_pct_net, triggers_fired
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                row["id"], row["mint"], row["ticker"], row["pair_address"],
                row["entry_price"], row["entry_ts"], row["size_sol"],
                row["thesis"], row["fees_buffer_pct"], row["status"],
                row["exit_ts"], row["exit_price"], row["exit_reason"],
                row["pnl_pct_net"], row["triggers_fired"],
            ),
        )
    return row


def close_position(
    *,
    position_id: str,
    exit_price: float,
    exit_reason: str,
    reentry_guard_seconds: int = 0,
) -> Optional[Dict[str, Any]]:
    """Mark a position as closed, compute realised P&L net of fees, and
    optionally set a re-entry guard on the mint. Returns the updated row
    or None if the position wasn't found / already closed."""
    with _write_lock:
        c = _conn()
        row = c.execute(
            "SELECT * FROM positions WHERE id = ? AND status = 'open'",
            (position_id,),
        ).fetchone()
        if not row:
            return None
        entry = float(row["entry_price"])
        fees = float(row["fees_buffer_pct"])
        raw_pct = ((float(exit_price) - entry) / entry) * 100.0 if entry else 0.0
        net_pct = raw_pct - fees
        now = time.time()
        c.execute(
            """
            UPDATE positions
               SET status='closed', exit_ts=?, exit_price=?, exit_reason=?,
                   pnl_pct_net=?
             WHERE id=?
            """,
            (now, float(exit_price), exit_reason, net_pct, position_id),
        )
        if reentry_guard_seconds and reentry_guard_seconds > 0:
            c.execute(
                """
                INSERT INTO reentry_guards (mint, guard_until_ts, reason)
                VALUES (?, ?, ?)
                ON CONFLICT(mint) DO UPDATE SET
                    guard_until_ts = excluded.guard_until_ts,
                    reason         = excluded.reason
                """,
                (row["mint"], now + float(reentry_guard_seconds), exit_reason),
            )
        # Re-read for the caller.
        row = c.execute(
            "SELECT * FROM positions WHERE id = ?", (position_id,)
        ).fetchone()
    return _row_to_dict(row) if row else None


def list_open_positions() -> List[Dict[str, Any]]:
    try:
        c = _conn()
        rows = c.execute(
            "SELECT * FROM positions WHERE status='open' ORDER BY entry_ts ASC"
        ).fetchall()
    except Exception as exc:
        log.warning("list_open_positions failed: %s", exc)
        return []
    return [_row_to_dict(r) for r in rows]


def list_positions_for_mint(mint: str, *, since_ts: Optional[float] = None) -> List[Dict[str, Any]]:
    """All positions (open + closed) for a mint, optionally filtered by
    entry_ts >= since_ts. Used for the 2/24h cap check."""
    try:
        c = _conn()
        if since_ts is not None:
            rows = c.execute(
                "SELECT * FROM positions WHERE mint=? AND entry_ts >= ? "
                "ORDER BY entry_ts ASC",
                (mint, float(since_ts)),
            ).fetchall()
        else:
            rows = c.execute(
                "SELECT * FROM positions WHERE mint=? ORDER BY entry_ts ASC",
                (mint,),
            ).fetchall()
    except Exception as exc:
        log.warning("list_positions_for_mint failed: %s", exc)
        return []
    return [_row_to_dict(r) for r in rows]


def list_recent_closed(limit: int = 25) -> List[Dict[str, Any]]:
    try:
        c = _conn()
        rows = c.execute(
            "SELECT * FROM positions WHERE status='closed' "
            "ORDER BY exit_ts DESC LIMIT ?",
            (int(limit),),
        ).fetchall()
    except Exception as exc:
        log.warning("list_recent_closed failed: %s", exc)
        return []
    return [_row_to_dict(r) for r in rows]


def get_position(position_id: str) -> Optional[Dict[str, Any]]:
    try:
        c = _conn()
        row = c.execute(
            "SELECT * FROM positions WHERE id = ?", (position_id,)
        ).fetchone()
    except Exception as exc:
        log.warning("get_position failed: %s", exc)
        return None
    return _row_to_dict(row) if row else None


def record_trigger_fired(position_id: str, trigger_id: str) -> bool:
    """Append `trigger_id` to a position's triggers_fired list. Returns True
    if it was newly added, False if already present (so the caller can skip
    sending). Atomic under _write_lock."""
    with _write_lock:
        c = _conn()
        row = c.execute(
            "SELECT triggers_fired FROM positions WHERE id = ?", (position_id,)
        ).fetchone()
        if not row:
            return False
        try:
            fired = json.loads(row["triggers_fired"] or "[]")
        except Exception:
            fired = []
        if trigger_id in fired:
            return False
        fired.append(trigger_id)
        c.execute(
            "UPDATE positions SET triggers_fired = ? WHERE id = ?",
            (json.dumps(fired), position_id),
        )
    return True


# ---------------------------------------------------------------------------
# Re-entry guard
# ---------------------------------------------------------------------------


def is_reentry_guarded(mint: str, now: Optional[float] = None) -> bool:
    """True iff the mint is currently inside a re-entry guard window."""
    t = now if now is not None else time.time()
    try:
        c = _conn()
        row = c.execute(
            "SELECT guard_until_ts FROM reentry_guards WHERE mint = ?",
            (mint,),
        ).fetchone()
    except Exception:
        return False
    if not row:
        return False
    return float(row["guard_until_ts"]) > t


def reentry_guard_until(mint: str) -> Optional[float]:
    try:
        c = _conn()
        row = c.execute(
            "SELECT guard_until_ts FROM reentry_guards WHERE mint = ?",
            (mint,),
        ).fetchone()
    except Exception:
        return None
    return float(row["guard_until_ts"]) if row else None


def clear_reentry_guard(mint: str) -> None:
    with _write_lock:
        c = _conn()
        c.execute("DELETE FROM reentry_guards WHERE mint = ?", (mint,))


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _row_to_dict(row: sqlite3.Row) -> Dict[str, Any]:
    d = dict(row)
    try:
        d["triggers_fired"] = json.loads(d.get("triggers_fired") or "[]")
    except Exception:
        d["triggers_fired"] = []
    return d
