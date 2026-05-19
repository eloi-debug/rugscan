"""Liquidity Bleed Monitor.

Watches a list of Solana token pairs and tracks how their DexScreener
liquidity changes over time. Computes a severity tier
(watch / bleeding / critical / dead) per token so the frontend can
render a live dashboard and fire browser notifications.

Design goals:
- Frontend-only surface (no Telegram, no email). All output is consumed
  via /api/watchlist endpoints.
- Zero external API cost: only DexScreener public endpoints.
- Persistence: watchlist mints survive process restarts via a JSON file.
  Per-tick history is kept in memory only (last 60 ticks per pair).
- Age-tiered polling: fresh tokens are checked more often than older ones.

This module is fully self-contained (no DB, no Redis). Start it once from
FastAPI's startup hook via `start_background_watcher()`.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import time
from collections import deque
from pathlib import Path
from typing import Any, Deque, Dict, List, Optional, Tuple

import httpx

from services import fib_analyzer
from services import alert_dispatcher

log = logging.getLogger("rugscan.liquidity_watcher")

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

# Where to persist the watchlist across restarts.
DATA_DIR = Path(
    os.environ.get(
        "RUGSCAN_DATA_DIR",
        str(Path(__file__).resolve().parent.parent / "data"),
    )
)
WATCHLIST_FILE = DATA_DIR / "watchlist.json"

DEXSCREENER_TOKEN_URL = "https://api.dexscreener.com/latest/dex/tokens/{mint}"
DEXSCREENER_PAIRS_URL = "https://api.dexscreener.com/latest/dex/pairs/solana/{pairs}"

# Watcher loop wakes up this often to scan for due pairs.
TICK_INTERVAL_SECONDS = 30

# How many ticks of history to keep per pair (for sparkline rendering).
HISTORY_MAX_TICKS = 60

# How many price/volume samples we keep for Fibonacci analysis. Must be at
# least fib_analyzer.DEFAULT_LOOKBACK (currently 30); we keep a little more
# to give the analyzer headroom and to render a clean ladder visualization.
PRICE_HISTORY_MAX = 60

# Floor below which a pool is effectively dead.
DEAD_FLOOR_USD = 2_000.0

# Auto-cleanup rules.
AUTO_REMOVE_AFTER_CRITICAL_SECONDS = 24 * 3600   # drop 24h after a critical alert
AUTO_REMOVE_STALE_SECONDS = 7 * 24 * 3600        # drop after 7 days w/ no bleed
AUTO_REMOVE_DEAD_SECONDS = 60 * 60               # drop after 1h sustained dead

# Force a fresh DexScreener token-level lookup (not just the cached pair
# poll) at this cadence. Catches silent liquidity migrations where the old
# pair still answers but is no longer the deepest pool. Edge case flagged
# in the F1 design review.
PAIR_RESOLVE_INTERVAL_SECONDS = 15 * 60


def _now() -> float:
    return time.time()


def _age_tier_seconds(first_seen_ts: float) -> int:
    """How often (in seconds) we should re-poll this token, based on age.

    Bleed risk is highest in the first hours, so we poll fast then back off.
    """
    age = _now() - first_seen_ts
    if age < 60 * 60:           # < 1h
        return 30
    if age < 6 * 60 * 60:       # 1-6h
        return 60
    if age < 24 * 60 * 60:      # 6-24h
        return 5 * 60
    return 15 * 60              # >1d


def _tier_for(
    current: float,
    baseline: float,
    peak: float,
    prev: Optional[float],
    sol_drop_pct: Optional[float],
    token_drop_pct: Optional[float],
) -> Tuple[str, str]:
    """Return (tier_id, human_reason) for the current liquidity sample.

    tier_id one of: 'safe' | 'watch' | 'bleeding' | 'critical' | 'dead'.
    """
    # Defensive: any non-positive baseline/peak means we can't meaningfully
    # compute deltas yet, so report 'safe' (first tick).
    if baseline <= 0 or peak <= 0:
        return "safe", "Baseline established."

    pct_from_baseline = (current - baseline) / baseline * 100.0
    pct_from_peak = (current - peak) / peak * 100.0
    pct_from_prev = (
        (current - prev) / prev * 100.0 if prev and prev > 0 else 0.0
    )

    # Floor breach => dead pool.
    if current < DEAD_FLOOR_USD:
        return "dead", f"Liquidity ${current:,.0f} below ${DEAD_FLOOR_USD:,.0f} floor."

    # One-sided drain (classic LP pull). SOL side drained hard while token
    # supply in pool barely moved.
    if (
        sol_drop_pct is not None
        and token_drop_pct is not None
        and sol_drop_pct >= 40.0
        and token_drop_pct < 10.0
    ):
        return "critical", (
            f"One-sided drain: SOL reserve −{sol_drop_pct:.0f}% while token "
            f"reserve only −{token_drop_pct:.0f}% — classic LP pull."
        )

    # Critical: deep drawdown from peak OR baseline.
    if pct_from_peak <= -60.0 or pct_from_baseline <= -60.0:
        return "critical", (
            f"Bled {abs(pct_from_peak):.0f}% from peak / "
            f"{abs(pct_from_baseline):.0f}% from baseline."
        )

    # Bleeding: meaningful drop or fast single-tick drop.
    if pct_from_baseline <= -30.0 or pct_from_peak <= -40.0 or pct_from_prev <= -30.0:
        if pct_from_prev <= -30.0:
            return "bleeding", f"Sudden −{abs(pct_from_prev):.0f}% in one tick."
        return "bleeding", (
            f"Down {abs(pct_from_baseline):.0f}% from baseline / "
            f"{abs(pct_from_peak):.0f}% from peak."
        )

    # Watch: early drawdown.
    if pct_from_baseline <= -20.0 or pct_from_peak <= -25.0:
        return "watch", (
            f"Early drawdown: {abs(pct_from_baseline):.0f}% from baseline."
        )

    return "safe", f"Liquidity stable ({pct_from_baseline:+.0f}% vs baseline)."


# ---------------------------------------------------------------------------
# Watchlist data class
# ---------------------------------------------------------------------------


class WatchedToken:
    """In-memory state for a single watched token."""

    __slots__ = (
        "mint", "pair_address", "dex_id", "symbol", "name",
        "first_seen_at", "added_at", "last_checked_at",
        "baseline_liq", "prev_liq", "peak_liq", "current_liq",
        "prev_sol_reserve", "current_sol_reserve",
        "prev_token_reserve", "current_token_reserve",
        "tier", "reason", "last_critical_at",
        "last_bleed_at", "last_tier_change_at",
        "history",
        # Fibonacci entry-signal module (opt-in per token).
        "track_fib", "price_history", "fib_state", "last_entry_signal_ts",
        # Set of Fib level keys ("382", "500", "618", "786") already crossed
        # in the current swing. Reset whenever a new swing forms
        # (entry_swing_high cleared). Used by the alert dispatcher to fire
        # "first sample at or below level since last reset" semantics.
        "levels_crossed_this_swing",
        # When we last forced a pair re-resolve, regardless of whether the
        # pair_address actually changed. Used to drive the 15-min cadence.
        "last_pair_resolve_at",
        # Last time we sent a Telegram alert for each (mint, signal-type)
        # so the dispatcher can enforce per-mint cooldowns. Keyed by:
        #   "fib_entry", "bleed_bleeding", "bleed_critical", "bleed_dead"
        "last_alert_at",
        # User-driven controls (set via /api/alerts/*):
        # If `snoozed_until` > now, drop all alerts for this mint silently.
        # If `muted` is True, drop alerts indefinitely until unmuted.
        "snoozed_until", "muted",
    )

    def __init__(self, mint: str, pair: Dict[str, Any], track_fib: bool = False):
        now = _now()
        self.mint = mint
        self.pair_address = pair.get("pairAddress")
        self.dex_id = pair.get("dexId")
        bt = pair.get("baseToken") or {}
        self.symbol = bt.get("symbol")
        self.name = bt.get("name")
        liq = float(((pair.get("liquidity") or {}).get("usd")) or 0)
        self.first_seen_at = now
        self.added_at = now
        self.last_checked_at = now
        self.baseline_liq = liq
        self.prev_liq = None  # type: Optional[float]
        self.peak_liq = liq
        self.current_liq = liq
        self.prev_sol_reserve: Optional[float] = None
        self.current_sol_reserve: Optional[float] = _extract_reserve(pair, "quote")
        self.prev_token_reserve: Optional[float] = None
        self.current_token_reserve: Optional[float] = _extract_reserve(pair, "base")
        self.tier = "safe"
        self.reason = "Baseline established."
        self.last_critical_at: Optional[float] = None
        self.last_bleed_at: Optional[float] = None
        self.last_tier_change_at = now
        self.history: Deque[Dict[str, float]] = deque(maxlen=HISTORY_MAX_TICKS)
        self.history.append({"ts": now, "liq": liq})
        # Fib module state.
        self.track_fib: bool = bool(track_fib)
        self.price_history: Deque[Dict[str, float]] = deque(
            maxlen=PRICE_HISTORY_MAX
        )
        sample = _build_price_sample(now, pair)
        if sample:
            self.price_history.append(sample)
        self.fib_state: Optional[Dict[str, Any]] = None
        self.last_entry_signal_ts: Optional[float] = None
        self.levels_crossed_this_swing: set = set()
        self.last_pair_resolve_at: float = now
        self.last_alert_at: Dict[str, float] = {}
        self.snoozed_until: Optional[float] = None
        self.muted: bool = False

    # ---- persistence ----

    def to_persist(self) -> Dict[str, Any]:
        """Subset that's safe and useful to persist across restarts.

        We don't persist the in-memory `history` ring buffer, the Fib
        price series, or transient per-tick deltas — those rebuild
        naturally after a restart.
        """
        return {
            "mint": self.mint,
            "pair_address": self.pair_address,
            "dex_id": self.dex_id,
            "symbol": self.symbol,
            "name": self.name,
            "first_seen_at": self.first_seen_at,
            "added_at": self.added_at,
            "baseline_liq": self.baseline_liq,
            "peak_liq": self.peak_liq,
            "track_fib": self.track_fib,
            # Persist alert dedupe state so restarts don't double-fire alerts
            # within the same swing or cooldown window. (Edge case caught in
            # the F1 design review.)
            "last_entry_signal_ts": self.last_entry_signal_ts,
            "levels_crossed_this_swing": sorted(self.levels_crossed_this_swing),
            "last_alert_at": self.last_alert_at,
            "snoozed_until": self.snoozed_until,
            "muted": self.muted,
        }

    @classmethod
    def from_persist(cls, raw: Dict[str, Any]) -> "WatchedToken":
        """Rehydrate a token from a persisted record. Returns a partially
        populated WatchedToken — the next poll tick fills in current values.
        """
        self = cls.__new__(cls)
        self.mint = raw["mint"]
        self.pair_address = raw.get("pair_address")
        self.dex_id = raw.get("dex_id")
        self.symbol = raw.get("symbol")
        self.name = raw.get("name")
        self.first_seen_at = float(raw.get("first_seen_at") or _now())
        self.added_at = float(raw.get("added_at") or self.first_seen_at)
        self.last_checked_at = 0.0  # force an immediate first poll
        self.baseline_liq = float(raw.get("baseline_liq") or 0)
        self.prev_liq = None
        self.peak_liq = float(raw.get("peak_liq") or self.baseline_liq)
        self.current_liq = self.baseline_liq
        self.prev_sol_reserve = None
        self.current_sol_reserve = None
        self.prev_token_reserve = None
        self.current_token_reserve = None
        self.tier = "safe"
        self.reason = "Rehydrated from disk; awaiting first poll."
        self.last_critical_at = None
        self.last_bleed_at = None
        self.last_tier_change_at = _now()
        self.history = deque(maxlen=HISTORY_MAX_TICKS)
        # Rehydrated Fib state — the analyzer state itself rebuilds on next
        # poll, but the alert-dedupe anchors must survive restarts so we
        # don't re-fire alerts the user already saw.
        self.track_fib = bool(raw.get("track_fib", False))
        self.price_history = deque(maxlen=PRICE_HISTORY_MAX)
        self.fib_state = None
        self.last_entry_signal_ts = raw.get("last_entry_signal_ts")
        crossed = raw.get("levels_crossed_this_swing") or []
        self.levels_crossed_this_swing = set(crossed)
        self.last_pair_resolve_at = _now()
        self.last_alert_at = dict(raw.get("last_alert_at") or {})
        self.snoozed_until = raw.get("snoozed_until")
        self.muted = bool(raw.get("muted", False))
        return self

    # ---- API serialization ----

    def to_api(self) -> Dict[str, Any]:
        baseline = self.baseline_liq or 0.0
        peak = self.peak_liq or 0.0
        prev = self.prev_liq
        cur = self.current_liq or 0.0
        delta_baseline = (
            (cur - baseline) / baseline * 100.0 if baseline > 0 else 0.0
        )
        delta_peak = (cur - peak) / peak * 100.0 if peak > 0 else 0.0
        delta_prev = (
            (cur - prev) / prev * 100.0 if prev and prev > 0 else None
        )

        # Build the Fib payload only when tracking is enabled. We strip the
        # internal `entry_swing_high` dedupe anchor — it's not useful to the
        # frontend and would just be noise.
        fib_payload: Optional[Dict[str, Any]] = None
        if self.track_fib:
            state = self.fib_state or {}
            fib_payload = {
                k: v for k, v in state.items() if k != "entry_swing_high"
            }
            # Always include the recent price/volume history so the UI can
            # render a Fib ladder with the current dot positioned correctly.
            fib_payload["samples"] = list(self.price_history)
            fib_payload["last_entry_signal_ts"] = self.last_entry_signal_ts

        return {
            "mint": self.mint,
            "pair_address": self.pair_address,
            "dex_id": self.dex_id,
            "symbol": self.symbol,
            "name": self.name,
            "first_seen_at": self.first_seen_at,
            "added_at": self.added_at,
            "last_checked_at": self.last_checked_at,
            "age_seconds": _now() - self.first_seen_at,
            "liquidity": {
                "current_usd": cur,
                "baseline_usd": baseline,
                "peak_usd": peak,
                "prev_usd": prev,
                "delta_from_baseline_pct": round(delta_baseline, 2),
                "delta_from_peak_pct": round(delta_peak, 2),
                "delta_from_prev_pct": (
                    round(delta_prev, 2) if delta_prev is not None else None
                ),
            },
            "tier": self.tier,
            "reason": self.reason,
            "last_critical_at": self.last_critical_at,
            "last_bleed_at": self.last_bleed_at,
            "last_tier_change_at": self.last_tier_change_at,
            "history": list(self.history),
            "track_fib": self.track_fib,
            "fib": fib_payload,
            "alerts": {
                "muted": self.muted,
                "snoozed_until": self.snoozed_until,
                "last_alert_at": dict(self.last_alert_at),
            },
        }


def _build_price_sample(ts: float, pair: Dict[str, Any]) -> Optional[Dict[str, float]]:
    """Extract a Fib-analyzer-shaped sample from a DexScreener pair.

    DexScreener gives us 5-minute volume and 5-minute tx counts (buys/sells)
    but not directly the USD split of buy vs sell volume. We approximate it
    by weighting the 5m volume by the buy/sell tx ratio — noisy but
    directionally correct, which is all the strict-mode confirmation needs.
    """
    try:
        price = float(pair.get("priceUsd") or 0)
    except (TypeError, ValueError):
        price = 0.0
    if price <= 0:
        return None
    vol_m5 = float(((pair.get("volume") or {}).get("m5")) or 0)
    txns_m5 = (pair.get("txns") or {}).get("m5") or {}
    try:
        buys = float(txns_m5.get("buys") or 0)
        sells = float(txns_m5.get("sells") or 0)
    except (TypeError, ValueError):
        buys = sells = 0.0
    total = buys + sells
    if total > 0 and vol_m5 > 0:
        buy_share = buys / total
        buy_vol = vol_m5 * buy_share
        sell_vol = vol_m5 * (1.0 - buy_share)
    else:
        # Fall back to splitting evenly if we have volume but no tx data.
        buy_vol = sell_vol = vol_m5 / 2.0 if vol_m5 > 0 else 0.0
    return {
        "ts": ts,
        "price": price,
        "buy_vol_usd": buy_vol,
        "sell_vol_usd": sell_vol,
    }


def _extract_reserve(pair: Dict[str, Any], side: str) -> Optional[float]:
    """Best-effort extraction of pool reserves from a DexScreener pair.

    DexScreener exposes `liquidity.base` (token-side units) and
    `liquidity.quote` (SOL/USDC-side units) on most Solana pairs.
    Returns None if not present.
    """
    liq = pair.get("liquidity") or {}
    val = liq.get(side)
    try:
        return float(val) if val is not None else None
    except (TypeError, ValueError):
        return None


# ---------------------------------------------------------------------------
# Watchlist registry (singleton)
# ---------------------------------------------------------------------------


class WatchlistRegistry:
    """Process-wide watchlist. All mutations are guarded by an asyncio lock so
    the background watcher and API requests can't interleave dangerously.
    """

    def __init__(self) -> None:
        self._tokens: Dict[str, WatchedToken] = {}
        self._lock = asyncio.Lock()
        self._loaded = False

    # ---- persistence ----

    def _ensure_data_dir(self) -> None:
        try:
            DATA_DIR.mkdir(parents=True, exist_ok=True)
        except Exception as exc:
            log.warning("could not create data dir %s: %s", DATA_DIR, exc)

    async def load_from_disk(self) -> None:
        """Rehydrate watchlist from disk on startup. Safe to call multiple
        times; only does work on first call."""
        if self._loaded:
            return
        async with self._lock:
            if self._loaded:
                return
            self._ensure_data_dir()
            if WATCHLIST_FILE.exists():
                try:
                    raw = json.loads(WATCHLIST_FILE.read_text("utf-8"))
                    for record in raw.get("tokens", []):
                        try:
                            tok = WatchedToken.from_persist(record)
                            self._tokens[tok.mint] = tok
                        except Exception as exc:
                            log.warning(
                                "skipping malformed watchlist record: %s", exc
                            )
                    log.info(
                        "liquidity watcher: loaded %d tokens from %s",
                        len(self._tokens), WATCHLIST_FILE,
                    )
                except Exception as exc:
                    log.warning("failed to read watchlist.json: %s", exc)
            self._loaded = True

    async def _save_to_disk_unlocked(self) -> None:
        """Internal: caller must already hold self._lock."""
        self._ensure_data_dir()
        try:
            payload = {
                "version": 1,
                "saved_at": _now(),
                "tokens": [t.to_persist() for t in self._tokens.values()],
            }
            tmp = WATCHLIST_FILE.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(payload, indent=2), "utf-8")
            tmp.replace(WATCHLIST_FILE)
        except Exception as exc:
            log.warning("failed to save watchlist.json: %s", exc)

    # ---- public API ----

    async def list(self) -> List[Dict[str, Any]]:
        await self.load_from_disk()
        async with self._lock:
            return [t.to_api() for t in self._tokens.values()]

    async def has(self, mint: str) -> bool:
        await self.load_from_disk()
        async with self._lock:
            return mint in self._tokens

    async def add(self, mint: str, track_fib: bool = False) -> Dict[str, Any]:
        """Add a mint to the watchlist. Resolves the deepest Solana pair from
        DexScreener and uses its current liquidity as the baseline.
        If `track_fib` is True, also runs the Fibonacci entry-signal module
        on every tick (opt-in per token to keep noise low).
        Raises ValueError if no valid pair exists.
        """
        await self.load_from_disk()
        async with self._lock:
            if mint in self._tokens:
                # If it's already on the list, just toggle the Fib flag if
                # asked. Don't reset baseline / peak.
                tok = self._tokens[mint]
                if track_fib and not tok.track_fib:
                    tok.track_fib = True
                    await self._save_to_disk_unlocked()
                return tok.to_api()

        pair = await _fetch_best_solana_pair(mint)
        if not pair:
            raise ValueError(
                "No Solana pair found on DexScreener for this mint."
            )

        async with self._lock:
            # Re-check under lock to avoid races.
            if mint in self._tokens:
                return self._tokens[mint].to_api()
            tok = WatchedToken(mint, pair, track_fib=track_fib)
            self._tokens[mint] = tok
            await self._save_to_disk_unlocked()
            log.info(
                "watchlist add: mint=%s symbol=%s baseline=$%.0f track_fib=%s",
                mint, tok.symbol, tok.baseline_liq, tok.track_fib,
            )
            return tok.to_api()

    async def set_track_fib(self, mint: str, value: bool) -> Optional[Dict[str, Any]]:
        """Toggle Fib tracking on an existing watched token. Returns the
        updated API payload, or None if the mint isn't on the watchlist.
        """
        await self.load_from_disk()
        async with self._lock:
            tok = self._tokens.get(mint)
            if not tok:
                return None
            if tok.track_fib == bool(value):
                return tok.to_api()
            tok.track_fib = bool(value)
            if not tok.track_fib:
                # Reset Fib state when turning off so it doesn't linger.
                tok.fib_state = None
                tok.last_entry_signal_ts = None
            await self._save_to_disk_unlocked()
            log.info("watchlist track_fib: mint=%s -> %s", mint, tok.track_fib)
            return tok.to_api()

    async def set_snooze(
        self, mint: str, hours: float
    ) -> Optional[Dict[str, Any]]:
        """Snooze all alerts for `mint` for `hours` hours (0 to clear).
        Returns the updated to_api() dict or None if not on watchlist.
        """
        await self.load_from_disk()
        async with self._lock:
            tok = self._tokens.get(mint)
            if not tok:
                return None
            tok.snoozed_until = (
                _now() + max(0.0, float(hours)) * 3600.0 if hours > 0 else None
            )
            await self._save_to_disk_unlocked()
            log.info(
                "alerts snooze: mint=%s hours=%s until=%s",
                mint, hours, tok.snoozed_until,
            )
            return tok.to_api()

    async def set_muted(
        self, mint: str, muted: bool
    ) -> Optional[Dict[str, Any]]:
        """Permanently mute/unmute alerts for `mint`. Returns updated
        to_api() dict or None."""
        await self.load_from_disk()
        async with self._lock:
            tok = self._tokens.get(mint)
            if not tok:
                return None
            tok.muted = bool(muted)
            await self._save_to_disk_unlocked()
            log.info("alerts mute: mint=%s muted=%s", mint, tok.muted)
            return tok.to_api()

    async def remove(self, mint: str) -> bool:
        await self.load_from_disk()
        async with self._lock:
            removed = self._tokens.pop(mint, None) is not None
            if removed:
                await self._save_to_disk_unlocked()
                log.info("watchlist remove: mint=%s", mint)
        return removed

    # ---- background loop helpers ----

    async def _due_tokens(self) -> List[WatchedToken]:
        async with self._lock:
            now = _now()
            return [
                t for t in self._tokens.values()
                if (now - t.last_checked_at) >= _age_tier_seconds(t.first_seen_at)
            ]

    async def _apply_tick(
        self, mint: str, pair: Optional[Dict[str, Any]]
    ) -> None:
        """Update a single token's state from a fresh DexScreener pair.

        If `pair` is None the poll failed; we still mark `last_checked_at`
        so we don't hammer DexScreener but we leave state unchanged.

        Alert dispatch (Telegram) is computed under the lock but actually
        sent after releasing it, so a slow Telegram call doesn't stall
        other watcher state mutations.
        """
        # `pending_alerts` collects (trigger_type, extra) tuples to fire
        # outside the lock once mutation is done.
        pending_alerts: List[Tuple[str, Dict[str, Any]]] = []
        token_snapshot: Optional[Dict[str, Any]] = None

        async with self._lock:
            tok = self._tokens.get(mint)
            if not tok:
                return
            now = _now()
            tok.last_checked_at = now

            if not pair:
                return

            new_liq = float(((pair.get("liquidity") or {}).get("usd")) or 0)
            new_sol = _extract_reserve(pair, "quote")
            new_tok = _extract_reserve(pair, "base")

            tok.prev_liq = tok.current_liq
            tok.current_liq = new_liq
            if new_liq > tok.peak_liq:
                tok.peak_liq = new_liq
            tok.prev_sol_reserve = tok.current_sol_reserve
            tok.current_sol_reserve = new_sol
            tok.prev_token_reserve = tok.current_token_reserve
            tok.current_token_reserve = new_tok

            # Append a fresh price/volume sample so the Fib analyzer has
            # rolling data even if `track_fib` is toggled on later.
            sample = _build_price_sample(now, pair)
            if sample:
                tok.price_history.append(sample)

            # One-sided drain math.
            sol_drop_pct = token_drop_pct = None
            if tok.prev_sol_reserve and tok.prev_sol_reserve > 0 and new_sol is not None:
                sol_drop_pct = (tok.prev_sol_reserve - new_sol) / tok.prev_sol_reserve * 100.0
            if tok.prev_token_reserve and tok.prev_token_reserve > 0 and new_tok is not None:
                token_drop_pct = (tok.prev_token_reserve - new_tok) / tok.prev_token_reserve * 100.0

            prev_tier = tok.tier
            new_tier, reason = _tier_for(
                current=new_liq,
                baseline=tok.baseline_liq,
                peak=tok.peak_liq,
                prev=tok.prev_liq,
                sol_drop_pct=sol_drop_pct,
                token_drop_pct=token_drop_pct,
            )
            if new_tier != tok.tier:
                tok.last_tier_change_at = now
            tok.tier = new_tier
            tok.reason = reason
            if new_tier == "critical":
                tok.last_critical_at = now
            if new_tier in ("bleeding", "critical", "dead"):
                tok.last_bleed_at = now

            tok.history.append({"ts": now, "liq": new_liq})

            # Bleed alert: fire only on transition INTO an alertable tier.
            # This naturally dedupes "still bleeding" repeats; the per-mint
            # 15-min cooldown in the dispatcher handles transitional flicker.
            if new_tier != prev_tier and new_tier in (
                "watch", "bleeding", "critical", "dead"
            ):
                pending_alerts.append((f"bleed_{new_tier}", {}))

            # Fibonacci entry-signal pass — opt-in per token.
            prev_signal = (tok.fib_state or {}).get("signal") if tok.fib_state else None
            prev_swing_high = (tok.fib_state or {}).get("entry_swing_high") if tok.fib_state else None
            if tok.track_fib and tok.price_history:
                try:
                    new_fib = fib_analyzer.analyze(
                        list(tok.price_history),
                        previous_state=tok.fib_state,
                    )
                    new_fib = fib_analyzer.carry_forward(new_fib, tok.fib_state)
                    new_signal = new_fib.get("signal")
                    new_swing_high = new_fib.get("entry_swing_high")

                    # Reset crossed-level tracker when the swing changes
                    # (carry_forward cleared entry_swing_high → new higher
                    # high formed). "First sample at or below level since
                    # last reset" semantics, per F1 spec.
                    if prev_swing_high and not new_swing_high:
                        tok.levels_crossed_this_swing = set()

                    # Fib entry signal — fires once per swing (analyzer
                    # dedupes via entry_swing_high anchor).
                    if new_signal == "entry" and prev_signal != "entry":
                        tok.last_entry_signal_ts = now
                        log.info(
                            "fib entry signal: mint=%s symbol=%s reason=%s",
                            tok.mint, tok.symbol, new_fib.get("reason"),
                        )
                        pending_alerts.append(("fib_entry", {}))

                    # Fib invalidated — fire on first transition. Pass the
                    # analyzer's classified kind through so the alert body
                    # can explain *which* invalidation triggered (swing
                    # break vs danger-zone slice vs failed swing).
                    if new_signal == "invalidated" and prev_signal != "invalidated":
                        pending_alerts.append((
                            "fib_invalidated",
                            {
                                "invalidation_kind":
                                    new_fib.get("invalidation_kind")
                                    or "danger_zone_through",
                            },
                        ))

                    # Fib zone watching — fire per newly-crossed active zone
                    # (500_618 or 618_786). "First sample at or below level
                    # since last reset" semantics: we only enter once per
                    # zone per swing. Above_382 / 382_500 are too shallow to
                    # alert on.
                    if new_signal in ("watching_zone", "entry"):
                        current_zone = new_fib.get("current_zone")
                        active_zones = ("500_618", "618_786")
                        if (
                            current_zone in active_zones
                            and current_zone not in tok.levels_crossed_this_swing
                        ):
                            tok.levels_crossed_this_swing.add(current_zone)
                            # Don't double up: entry already alerts on the
                            # same condition.
                            if new_signal != "entry":
                                pending_alerts.append(
                                    ("fib_watching",
                                     {"fib_level": current_zone})
                                )

                    tok.fib_state = new_fib
                except Exception as exc:
                    log.warning(
                        "fib analyzer failed for %s: %s", tok.mint, exc
                    )

            # Snapshot for dispatch (must capture under lock so async send
            # doesn't race a concurrent mutation).
            if pending_alerts:
                token_snapshot = tok.to_api()
                # Save now — dedupe anchors must hit disk before any send
                # so a crash mid-dispatch can't replay alerts on restart.
                await self._save_to_disk_unlocked()

        # ---- Dispatch outside the lock ----
        if pending_alerts and token_snapshot is not None:
            async with self._lock:
                tok = self._tokens.get(mint)
                last_alert_at = tok.last_alert_at if tok else {}
                muted = tok.muted if tok else False
                snoozed = tok.snoozed_until if tok else None
            for trigger_type, extra in pending_alerts:
                try:
                    result = await alert_dispatcher.dispatch_alert(
                        trigger_type=trigger_type,
                        token_api=token_snapshot,
                        last_alert_at=last_alert_at,
                        muted=muted,
                        snoozed_until=snoozed,
                        extra=extra,
                    )
                    if result.sent:
                        log.info(
                            "alert sent: type=%s mint=%s alert_id=%s",
                            trigger_type, mint, result.alert_id,
                        )
                        # last_alert_at was mutated in-place by dispatcher.
                        # Persist the updated cooldown anchor.
                        async with self._lock:
                            cur = self._tokens.get(mint)
                            if cur:
                                cur.last_alert_at = dict(last_alert_at)
                            await self._save_to_disk_unlocked()
                    else:
                        log.debug(
                            "alert suppressed: type=%s mint=%s reason=%s",
                            trigger_type, mint, result.reason,
                        )
                except Exception as exc:
                    log.exception(
                        "alert dispatch failed for %s %s: %s",
                        trigger_type, mint, exc,
                    )

    async def _cleanup(self) -> None:
        """Drop tokens past their retention rules."""
        async with self._lock:
            now = _now()
            to_remove: List[str] = []
            for mint, tok in self._tokens.items():
                # Sustained dead pool: stay dead for 1h => drop.
                if tok.tier == "dead" and tok.last_tier_change_at and (
                    now - tok.last_tier_change_at
                ) >= AUTO_REMOVE_DEAD_SECONDS:
                    to_remove.append(mint)
                    continue
                # Critical was fired and 24h has passed => drop.
                if tok.last_critical_at and (
                    now - tok.last_critical_at
                ) >= AUTO_REMOVE_AFTER_CRITICAL_SECONDS:
                    to_remove.append(mint)
                    continue
                # Stale: >7d watching with no bleed event => drop.
                if (
                    not tok.last_bleed_at
                    and (now - tok.added_at) >= AUTO_REMOVE_STALE_SECONDS
                ):
                    to_remove.append(mint)
            for mint in to_remove:
                self._tokens.pop(mint, None)
                log.info("watchlist auto-remove: mint=%s", mint)
            if to_remove:
                await self._save_to_disk_unlocked()


REGISTRY = WatchlistRegistry()


# ---------------------------------------------------------------------------
# DexScreener fetchers
# ---------------------------------------------------------------------------


async def _fetch_best_solana_pair(mint: str) -> Optional[Dict[str, Any]]:
    """Resolve a mint to its deepest Solana pair on DexScreener."""
    url = DEXSCREENER_TOKEN_URL.format(mint=mint)
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            r = await client.get(url)
            if r.status_code != 200:
                log.warning("dexscreener token lookup %s: %s", mint, r.status_code)
                return None
            data = r.json()
    except Exception as exc:
        log.warning("dexscreener token lookup failed for %s: %s", mint, exc)
        return None
    pairs = (data or {}).get("pairs") or []
    sol_pairs = [p for p in pairs if (p or {}).get("chainId") == "solana"]
    if not sol_pairs:
        return None
    sol_pairs.sort(
        key=lambda p: float(((p or {}).get("liquidity") or {}).get("usd") or 0),
        reverse=True,
    )
    return sol_pairs[0]


async def _fetch_pairs_batch(
    pair_addresses: List[str],
) -> Dict[str, Dict[str, Any]]:
    """Look up a batch of Solana pair addresses by pair address.

    DexScreener supports up to ~30 comma-separated pairs per request.
    Returns {pair_address: pair_dict} for whatever came back.
    """
    out: Dict[str, Dict[str, Any]] = {}
    if not pair_addresses:
        return out
    for chunk_start in range(0, len(pair_addresses), 30):
        chunk = pair_addresses[chunk_start:chunk_start + 30]
        url = DEXSCREENER_PAIRS_URL.format(pairs=",".join(chunk))
        try:
            async with httpx.AsyncClient(timeout=10.0) as client:
                r = await client.get(url)
                if r.status_code != 200:
                    log.warning("dexscreener pairs batch http %s", r.status_code)
                    continue
                data = r.json()
        except Exception as exc:
            log.warning("dexscreener pairs batch failed: %s", exc)
            continue
        for p in (data or {}).get("pairs") or []:
            addr = (p or {}).get("pairAddress")
            if addr:
                out[addr] = p
    return out


# ---------------------------------------------------------------------------
# Background loop
# ---------------------------------------------------------------------------


_watcher_task: Optional[asyncio.Task] = None


async def _watcher_loop() -> None:
    """Forever: every TICK_INTERVAL_SECONDS, poll due pairs and update state."""
    log.info("liquidity watcher loop starting")
    try:
        await REGISTRY.load_from_disk()
    except Exception as exc:
        log.warning("liquidity watcher: initial load failed: %s", exc)

    while True:
        try:
            due = await REGISTRY._due_tokens()
            if due:
                pair_addrs = [t.pair_address for t in due if t.pair_address]
                # Resolve mint -> latest pair via the batched endpoint, keeping
                # a fallback for pairs that have rotated/disappeared.
                fresh = await _fetch_pairs_batch(pair_addrs)
                now = _now()
                for tok in due:
                    pair = fresh.get(tok.pair_address) if tok.pair_address else None
                    # Forced periodic re-resolve: catches silent liquidity
                    # migrations where the old pair still answers but is no
                    # longer the deepest pool.
                    needs_forced_resolve = (
                        now - (tok.last_pair_resolve_at or 0)
                        >= PAIR_RESOLVE_INTERVAL_SECONDS
                    )
                    if not pair or needs_forced_resolve:
                        fresh_pair = await _fetch_best_solana_pair(tok.mint)
                        if fresh_pair:
                            new_addr = fresh_pair.get("pairAddress")
                            if new_addr and new_addr != tok.pair_address:
                                log.info(
                                    "pair re-resolved: mint=%s old=%s new=%s dex=%s",
                                    tok.mint, tok.pair_address, new_addr,
                                    fresh_pair.get("dexId"),
                                )
                                tok.pair_address = new_addr
                                tok.dex_id = fresh_pair.get("dexId")
                            pair = fresh_pair
                        tok.last_pair_resolve_at = now
                    await REGISTRY._apply_tick(tok.mint, pair)
            await REGISTRY._cleanup()
        except Exception as exc:
            log.exception("liquidity watcher tick failed: %s", exc)
        await asyncio.sleep(TICK_INTERVAL_SECONDS)


def start_background_watcher() -> None:
    """Spawn the background loop. Idempotent — safe to call from FastAPI's
    startup hook even if the module reloads.
    """
    global _watcher_task
    if _watcher_task and not _watcher_task.done():
        return
    loop = asyncio.get_event_loop()
    _watcher_task = loop.create_task(_watcher_loop(), name="liquidity-watcher")
    log.info("liquidity watcher background task scheduled")
