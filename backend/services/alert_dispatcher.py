"""Telegram alert dispatcher for the Watchlist Signals bot.

Process-isolated from the existing solscanner bot:
    - separate bot token  (WATCHLIST_BOT_TOKEN)
    - separate channel    (WATCHLIST_CHAT_ID)
    - separate rate limits, separate failure blast radius

Responsibilities:
    1. Build a schema-validated alert payload from raw watcher state.
    2. Apply per-mint / per-trigger-type cooldown (default 15 min).
    3. Apply user-driven mute + snooze gates.
    4. Render a clean Markdown message with inline-button affordances.
    5. POST to Telegram with bounded retry + backoff.
    6. Record every attempt (success or failure) in the SQLite alert log.

Severity tiers (locked with user 2026-05-15):
    fib_entry        -> push   (Notification.disable=False)
    bleed_critical   -> push
    bleed_dead       -> push
    bleed_bleeding   -> push   (USER OVERRIDE: actionable, not postmortem)
    fib_watching     -> silent
    fib_invalidated  -> silent
    bleed_watch      -> silent

This module is intentionally NOT a singleton class — the dispatcher is a
pure function `dispatch_alert(...)` that can be called from anywhere
(currently the liquidity watcher's tick handler) and is safe under asyncio
concurrency because each call writes its own SQLite row and Telegram
request.
"""
from __future__ import annotations

import asyncio
import logging
import os
import time
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple

import httpx
from pydantic import BaseModel, Field, ValidationError

from services import alert_log

log = logging.getLogger("rugscan.alert_dispatcher")

# ---------------------------------------------------------------------------
# Configuration (env-driven, all optional; if creds missing we no-op)
# ---------------------------------------------------------------------------

WATCHLIST_BOT_TOKEN = os.environ.get("WATCHLIST_BOT_TOKEN", "").strip()
WATCHLIST_CHAT_ID = os.environ.get("WATCHLIST_CHAT_ID", "").strip()

# F2 PR-A: dedicated bot for exit signals. Falls back to WATCHLIST_* if not
# set so existing deployments keep working without env changes.
EXITS_BOT_TOKEN = os.environ.get("EXITS_BOT_TOKEN", "").strip() or WATCHLIST_BOT_TOKEN
EXITS_CHAT_ID = os.environ.get("EXITS_CHAT_ID", "").strip() or WATCHLIST_CHAT_ID

# Global kill-switch. Set to "false" to keep the analyzer running but
# silently drop all outbound Telegram traffic. The watcher UI still works.
ALERTS_ENABLED = os.environ.get("ALERTS_ENABLED", "true").strip().lower() != "false"
# Independent kill-switch for the exit bot so F2 can be disabled without
# touching F1 traffic.
EXITS_ENABLED = os.environ.get("EXITS_ENABLED", "true").strip().lower() != "false"

# Consolidation window: if multiple exit triggers fire on the same position
# within this many seconds, they merge into one Telegram message.
EXIT_CONSOLIDATION_WINDOW_SEC = float(
    os.environ.get("EXIT_CONSOLIDATION_WINDOW_SEC", "30")
)

# Per-mint cooldown per trigger type (seconds). Locked at 15 min in the spec.
COOLDOWN_SECONDS = int(os.environ.get("WATCHLIST_ALERT_COOLDOWN_SECONDS", "900"))

# Telegram send retries on transient errors.
SEND_RETRIES = 3
SEND_RETRY_BACKOFF = 1.5  # seconds; multiplied by attempt number

TELEGRAM_API = "https://api.telegram.org/bot{token}/sendMessage"

# Exit trigger registry. Tier ordering matters: when multiple triggers fire
# inside a consolidation window we surface the highest-priority emoji.
EXIT_TRIGGER_META: Dict[str, Dict[str, Any]] = {
    "exit_backstop_25": {
        "emoji": "🛑",
        "short": "−25% backstop",
        "detail": "Hard −25% net P&L backstop hit \u2014 immediate full exit.",
        "priority": 100,
    },
    "exit_t15_hard": {
        "emoji": "⏱️",
        "short": "T+15 hard exit",
        "detail": "Position still red 15 minutes in \u2014 thesis failing, full exit.",
        "priority": 80,
    },
    "exit_t60_recheck": {
        "emoji": "\U0001f9ed",
        "short": "T+60 thesis recheck",
        "detail": "60 minutes in \u2014 re-justify the thesis in writing or exit.",
        "priority": 60,
    },
    "exit_t5_flat": {
        "emoji": "\u23F0",
        "short": "T+5 flat",
        "detail": "5 minutes in and not net green \u2014 consider half exit.",
        "priority": 40,
    },
    "exit_t10_green_move_stop": {
        "emoji": "\U0001F7E2",
        "short": "T+10 green",
        "detail": "10 minutes in and net green \u2014 ratchet stop to entry, let runner breathe.",
        "priority": 20,
    },
}

# Severity -> Telegram disable_notification flag.
# fib_watching and fib_invalidated were promoted to push on 2026-05-19 per
# user request: they want a live ping the moment a watched token reaches a
# Fib zone (so they can prep) and the moment the setup breaks (so they can
# unstage). bleed_watch stays silent — it's an early signal, not actionable.
PUSH_TRIGGERS = {
    "fib_entry",
    "fib_watching",
    "fib_invalidated",
    "bleed_bleeding",
    "bleed_critical",
    "bleed_dead",
    # F2 exit triggers — ALL push. Exit decisions are time-sensitive.
    "exit_backstop_25",
    "exit_t5_flat",
    "exit_t10_green_move_stop",
    "exit_t15_hard",
    "exit_t60_recheck",
    "exit_consolidated",  # the merged message when several fire at once
}
SILENT_TRIGGERS = {"bleed_watch"}


# ---------------------------------------------------------------------------
# Schema (pydantic)
# ---------------------------------------------------------------------------


class AlertPayload(BaseModel):
    """Schema-validated alert payload. Any field added here must also be
    accepted by `_render_message`."""

    alert_id: str = Field(..., min_length=8, max_length=64)
    mint: str = Field(..., min_length=32, max_length=64)
    ticker: Optional[str] = None
    name: Optional[str] = None
    pair_address: Optional[str] = None
    dex_id: Optional[str] = None

    trigger_type: str = Field(...)
    severity: str = Field(...)  # "push" | "silent"
    title: str = Field(..., min_length=1, max_length=120)
    body: str = Field(..., min_length=1, max_length=1500)

    # Quantitative context (any subset; all optional)
    current_price: Optional[float] = None
    current_liquidity_usd: Optional[float] = None
    delta_baseline_pct: Optional[float] = None
    delta_peak_pct: Optional[float] = None
    fib_level: Optional[str] = None      # "382" | "500" | "618" | "786"
    fib_swing_low: Optional[float] = None
    fib_swing_high: Optional[float] = None
    reason: Optional[str] = None

    ts: float


# ---------------------------------------------------------------------------
# Result type (returned to caller; the watcher logs at info on success)
# ---------------------------------------------------------------------------


@dataclass
class DispatchResult:
    sent: bool
    reason: str
    alert_id: Optional[str] = None
    telegram_msg_id: Optional[int] = None
    error: Optional[str] = None


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


async def dispatch_alert(
    *,
    trigger_type: str,
    token_api: Dict[str, Any],
    last_alert_at: Dict[str, float],
    muted: bool,
    snoozed_until: Optional[float],
    extra: Optional[Dict[str, Any]] = None,
) -> DispatchResult:
    """Render, gate, and send one alert for a watched token.

    Args:
        trigger_type: one of PUSH_TRIGGERS | SILENT_TRIGGERS.
        token_api: the watched token's `to_api()` dict (so we don't have to
            re-marshal it from the watcher; one source of truth).
        last_alert_at: mutable dict on the WatchedToken; we read & update it
            so the caller doesn't have to repeat cooldown math.
        muted, snoozed_until: user-driven gates from the WatchedToken.
        extra: optional per-trigger context (e.g. {"fib_level": "618"}).

    Returns a DispatchResult. The caller should update its own
    `last_alert_at[trigger_type]` from the result's ts if `sent == True`.
    """
    if not ALERTS_ENABLED:
        return DispatchResult(sent=False, reason="alerts disabled by env")

    # 1. Mute / snooze gates (silent drop — still log for audit)
    now = time.time()
    if muted:
        return DispatchResult(sent=False, reason="mint muted")
    if snoozed_until and snoozed_until > now:
        return DispatchResult(
            sent=False,
            reason=f"snoozed for {int(snoozed_until - now)}s more",
        )

    # 1b. Re-entry guard: suppress F1 entry signals on mints we just exited.
    # Bleed alerts still fire (the exit was ours, the bleed is informational).
    if trigger_type in {"fib_entry", "fib_watching"}:
        try:
            from services import positions_db  # local import to avoid cycle at module load
            mint_val = token_api.get("mint") or token_api.get("address") or ""
            if mint_val and positions_db.is_reentry_guarded(mint_val):
                return DispatchResult(
                    sent=False,
                    reason="reentry_guard active",
                )
        except Exception as exc:  # noqa: BLE001 — guard must never break dispatch
            log.debug("reentry guard lookup failed for %s: %s", trigger_type, exc)

    # 2. Cooldown (per mint, per trigger type)
    last = last_alert_at.get(trigger_type)
    if last and (now - last) < COOLDOWN_SECONDS:
        return DispatchResult(
            sent=False,
            reason=f"cooldown {int(COOLDOWN_SECONDS - (now - last))}s remaining",
        )

    # 3. Credentials check (so we don't try to POST to a missing token)
    if not WATCHLIST_BOT_TOKEN or not WATCHLIST_CHAT_ID:
        return DispatchResult(
            sent=False,
            reason="WATCHLIST_BOT_TOKEN or WATCHLIST_CHAT_ID not configured",
        )

    # 4. Build + validate payload
    try:
        payload = _build_payload(trigger_type, token_api, extra or {})
    except ValidationError as exc:
        log.warning("alert payload validation failed: %s", exc)
        return DispatchResult(sent=False, reason="schema validation failed",
                              error=str(exc))

    # 5. Render Markdown + inline keyboard
    text = _render_message(payload)
    keyboard = _build_keyboard(payload)
    disable_notification = payload.severity == "silent"

    # 6. Send with bounded retry
    sent_ok, msg_id, err = await _telegram_send(
        text=text,
        reply_markup=keyboard,
        disable_notification=disable_notification,
    )

    # 7. Always record (success or failure)
    alert_log.record(
        alert_id=payload.alert_id,
        mint=payload.mint,
        ticker=payload.ticker,
        trigger_type=payload.trigger_type,
        severity=payload.severity,
        payload=payload.model_dump(),
        sent_ok=sent_ok,
        telegram_msg_id=msg_id,
        error=err,
    )

    if sent_ok:
        # Update cooldown anchor (caller persists this onto WatchedToken).
        last_alert_at[trigger_type] = now
        return DispatchResult(
            sent=True,
            reason="ok",
            alert_id=payload.alert_id,
            telegram_msg_id=msg_id,
        )
    return DispatchResult(
        sent=False, reason="telegram send failed",
        alert_id=payload.alert_id, error=err,
    )


# ---------------------------------------------------------------------------
# Internals
# ---------------------------------------------------------------------------


def _build_payload(
    trigger_type: str,
    tok: Dict[str, Any],
    extra: Dict[str, Any],
) -> AlertPayload:
    """Translate watcher state into an AlertPayload. Pure function."""
    severity = "push" if trigger_type in PUSH_TRIGGERS else "silent"
    liq = tok.get("liquidity") or {}
    fib = tok.get("fib") or {}
    ticker = tok.get("symbol")
    label = ticker or _short_mint(tok.get("mint", ""))

    title, body = _title_and_body(trigger_type, label, tok, liq, fib, extra)

    return AlertPayload(
        alert_id=alert_log.new_alert_id(),
        mint=tok.get("mint", ""),
        ticker=ticker,
        name=tok.get("name"),
        pair_address=tok.get("pair_address"),
        dex_id=tok.get("dex_id"),
        trigger_type=trigger_type,
        severity=severity,
        title=title,
        body=body,
        current_price=_safe_float((fib.get("samples") or [{}])[-1].get("price")
                                  if fib.get("samples") else None),
        current_liquidity_usd=_safe_float(liq.get("current_usd")),
        delta_baseline_pct=_safe_float(liq.get("delta_from_baseline_pct")),
        delta_peak_pct=_safe_float(liq.get("delta_from_peak_pct")),
        fib_level=extra.get("fib_level"),
        fib_swing_low=_safe_float(fib.get("swing_low")),
        fib_swing_high=_safe_float(fib.get("swing_high")),
        reason=tok.get("reason") or fib.get("reason"),
        ts=time.time(),
    )


# Human-readable explanations for each invalidation kind. The analyzer tags
# the kind on `fib.invalidation_kind`; the watcher passes it through `extra`.
# Keep these short — they ride in the Telegram body.
_INVALIDATION_EXPLAINERS = {
    "swing_break": (
        "Price closed below the 100% (swing-low) level, breaking the "
        "structure the Fib was anchored to."
    ),
    "danger_zone_through": (
        "Price sliced through the 0.786 \"danger zone\" without reacting \u2014 "
        "the move is likely reversing rather than retracing."
    ),
    "failed_swing": (
        "Swing failed: drawn on too small a swing, ranging market, or a "
        "failed trend continuation."
    ),
}


def _title_and_body(
    trigger_type: str,
    label: str,
    tok: Dict[str, Any],
    liq: Dict[str, Any],
    fib: Dict[str, Any],
    extra: Dict[str, Any],
) -> Tuple[str, str]:
    """Render trigger-specific title + body strings.

    Body strings are plain text; the dispatcher wraps with HTML (parse_mode
    HTML) so we only need to keep < > & out of interpolated values. Title is
    rendered inside <b>...</b>; body uses <b>label</b> + <i>reason</i> for
    emphasis.
    """
    fmt_liq = _fmt_usd(liq.get("current_usd"))
    delta_b = liq.get("delta_from_baseline_pct")
    fmt_db = f"{delta_b:+.1f}%" if isinstance(delta_b, (int, float)) else "—"
    elabel = _html_escape(label)

    if trigger_type == "fib_entry":
        title = f"🎯 {label} — Fib ENTRY"
        body = (
            f"<b>{elabel}</b> hit Fibonacci entry conditions.\n"
            f"<i>{_html_escape(fib.get('reason') or 'Strict-mode confirmation passed.')}</i>\n"
            f"Liquidity {fmt_liq} ({fmt_db} vs baseline)."
        )
    elif trigger_type == "bleed_bleeding":
        title = f"🩸 {label} — Bleeding"
        body = (
            f"<b>{elabel}</b> is bleeding liquidity.\n"
            f"<i>{_html_escape(tok.get('reason') or '')}</i>\n"
            f"Liquidity {fmt_liq} ({fmt_db} vs baseline)."
        )
    elif trigger_type == "bleed_critical":
        title = f"💀 {label} — Critical"
        body = (
            f"<b>{elabel}</b> is in critical drawdown.\n"
            f"<i>{_html_escape(tok.get('reason') or '')}</i>\n"
            f"Liquidity {fmt_liq} ({fmt_db} vs baseline)."
        )
    elif trigger_type == "bleed_dead":
        title = f"☠️ {label} — Dead pool"
        body = (
            f"<b>{elabel}</b> pool effectively dead.\n"
            f"<i>{_html_escape(tok.get('reason') or '')}</i>\n"
            f"Liquidity {fmt_liq} ({fmt_db} vs baseline)."
        )
    elif trigger_type == "fib_watching":
        level_raw = extra.get("fib_level") or "?"
        level_label = {
            "500_618": "50\u201361.8%",
            "618_786": "61.8\u201378.6%",
        }.get(level_raw, str(level_raw))
        title = f"👀 {label} — Fib in zone ({level_label})"
        body = (
            f"<b>{elabel}</b> entered the {_html_escape(level_label)} Fib "
            f"retracement zone.\n"
            f"<i>{_html_escape(fib.get('reason') or 'Watching for confirmation.')}</i>"
        )
    elif trigger_type == "fib_invalidated":
        kind = extra.get("invalidation_kind") or "danger_zone_through"
        explainer = _INVALIDATION_EXPLAINERS.get(
            kind, _INVALIDATION_EXPLAINERS["danger_zone_through"]
        )
        kind_titles = {
            "swing_break": "swing broken",
            "danger_zone_through": "0.786 sliced through",
            "failed_swing": "failed swing",
        }
        kind_label = kind_titles.get(kind, "swing invalidated")
        title = f"📉 {label} — Fib invalidated ({kind_label})"
        body = (
            f"<b>{elabel}</b> — Fib setup invalidated.\n"
            f"<i>{_html_escape(explainer)}</i>\n"
            f"{_html_escape(fib.get('reason') or '')}".rstrip()
        )
    elif trigger_type == "bleed_watch":
        title = f"⚠️ {label} — Watch"
        body = (
            f"<b>{elabel}</b> early drawdown.\n"
            f"<i>{_html_escape(tok.get('reason') or '')}</i>\n"
            f"Liquidity {fmt_liq} ({fmt_db} vs baseline)."
        )
    else:
        title = f"{label} — {trigger_type}"
        body = _html_escape(tok.get("reason") or fib.get("reason") or "Alert")

    return title, body


def _render_message(p: AlertPayload) -> str:
    """Build the final HTML text body sent to Telegram. Includes deeplinks +
    footer alert id. Telegram HTML mode is much more forgiving than Markdown
    — we only need to escape `<`, `>`, `&` inside text we don't control.
    """
    mint = p.mint
    chart = f"https://dexscreener.com/solana/{p.pair_address}" if p.pair_address else f"https://dexscreener.com/solana/{mint}"
    solscan = f"https://solscan.io/token/{mint}"
    rugcheck = f"https://rugcheck.xyz/tokens/{mint}"
    jupiter = f"https://jup.ag/swap/SOL-{mint}"

    parts = [
        f"<b>{_html_escape(p.title)}</b>",
        "",
        p.body,  # body is already HTML-safe; built by _title_and_body
        "",
        f'<a href="{chart}">Chart</a> · <a href="{solscan}">Solscan</a> · '
        f'<a href="{rugcheck}">RugCheck</a> · <a href="{jupiter}">Swap</a>',
        "",
        f"<code>alert:{_html_escape(p.alert_id)} · mint:{_html_escape(_short_mint(p.mint))}</code>",
    ]
    return "\n".join(parts)


def _build_keyboard(p: AlertPayload) -> Dict[str, Any]:
    """Inline keyboard with Snooze 1h and Mute Mint buttons. The callback
    handler in server.py interprets `snooze_1h:<alert_id>` and
    `mute:<mint>` strings."""
    return {
        "inline_keyboard": [
            [
                {"text": "🔕 Snooze 1h", "callback_data": f"snooze_1h:{p.alert_id}"},
                {"text": "🚫 Mute mint", "callback_data": f"mute:{p.mint[:48]}"},
            ],
        ]
    }


async def _telegram_send(
    *,
    text: str,
    reply_markup: Dict[str, Any],
    disable_notification: bool,
    bot_token: Optional[str] = None,
    chat_id: Optional[str] = None,
) -> Tuple[bool, Optional[int], Optional[str]]:
    """POST to sendMessage with bounded retry. Returns (ok, msg_id, error).

    If `bot_token`/`chat_id` are omitted we fall back to the F1 entry bot
    (WATCHLIST_*). F2 callers pass EXITS_BOT_TOKEN / EXITS_CHAT_ID.
    """
    token = bot_token or WATCHLIST_BOT_TOKEN
    chat = chat_id or WATCHLIST_CHAT_ID
    url = TELEGRAM_API.format(token=token)
    body = {
        "chat_id": chat,
        "text": text,
        # HTML mode (not Markdown) so tickers with _ * etc. don't break the
        # parser. See _html_escape comment.
        "parse_mode": "HTML",
        "disable_web_page_preview": True,
        "disable_notification": disable_notification,
        "reply_markup": reply_markup,
    }
    last_err: Optional[str] = None
    async with httpx.AsyncClient(timeout=15.0) as client:
        for attempt in range(1, SEND_RETRIES + 1):
            try:
                r = await client.post(url, json=body)
                if r.status_code == 200:
                    data = r.json()
                    if data.get("ok"):
                        msg_id = (data.get("result") or {}).get("message_id")
                        return True, msg_id, None
                    last_err = f"telegram ok=false: {data}"
                elif r.status_code == 429:
                    # Honor Telegram's retry-after if present.
                    retry_after = float(
                        r.headers.get("retry-after")
                        or (r.json().get("parameters") or {}).get("retry_after")
                        or attempt
                    )
                    last_err = f"telegram 429; retry_after={retry_after}"
                    log.warning("telegram rate-limited: sleeping %ss", retry_after)
                    await asyncio.sleep(retry_after)
                    continue
                else:
                    last_err = f"telegram http {r.status_code}: {r.text[:200]}"
            except Exception as exc:
                last_err = f"telegram exception: {exc}"
            # Backoff between attempts unless it was the last one.
            if attempt < SEND_RETRIES:
                await asyncio.sleep(SEND_RETRY_BACKOFF * attempt)
    log.warning("telegram send failed after %d attempts: %s",
                SEND_RETRIES, last_err)
    return False, None, last_err


# ---------------------------------------------------------------------------
# small helpers
# ---------------------------------------------------------------------------


def _safe_float(v: Any) -> Optional[float]:
    try:
        if v is None:
            return None
        return float(v)
    except (TypeError, ValueError):
        return None


def _short_mint(mint: str) -> str:
    if not mint or len(mint) < 10:
        return mint or ""
    return f"{mint[:4]}…{mint[-4:]}"


def _fmt_usd(n: Any) -> str:
    f = _safe_float(n)
    if f is None:
        return "—"
    if f >= 1_000_000:
        return f"${f / 1_000_000:.2f}M"
    if f >= 1_000:
        return f"${f / 1_000:.1f}K"
    return f"${f:.0f}"


def _md_escape(s: str) -> str:
    # Retained for backwards compat with anything still routing through
    # Markdown mode. New code path is HTML — see _html_escape.
    return (
        (s or "")
        .replace("_", r"\_")
        .replace("*", r"\*")
    )


def _html_escape(s: Optional[str]) -> str:
    """Escape user-controlled text for Telegram parse_mode=HTML.

    Telegram's HTML mode only requires escaping &, <, >. Tickers with `_`,
    `*`, brackets, or backticks pass through verbatim — which is why we
    switched away from Markdown after seeing repeated HTTP 400 \"can't parse
    entities\" errors on tokens like MC, MUGI, etc.
    """
    if not s:
        return ""
    return (
        s.replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
    )


# ===========================================================================
# F2 PR-A: Exit alert dispatch
# ===========================================================================
#
# Why a parallel function instead of overloading dispatch_alert():
#   - Exit alerts are anchored on a position_id, not a WatchedToken; the
#     cooldown / mute model is per-position, not per-mint.
#   - Consolidation: multiple triggers can fire within a 30s window and we
#     need to merge them into one Telegram message.
#   - Routing: F2 uses its own bot/chat by default (EXITS_BOT_TOKEN/CHAT_ID).
#
# The shared underlying primitives (alert_log, _telegram_send, severity tier
# enforcement, HTML escaping) are reused verbatim.

from services import positions_db  # noqa: E402  (kept here to avoid circular
                                   # imports at module top — positions_db
                                   # has no inbound deps on this module)


@dataclass
class _ExitConsolidator:
    """Per-process buffer that holds pending exit triggers per position so
    we can merge ones that fire within EXIT_CONSOLIDATION_WINDOW_SEC.

    Single source of truth: the position_tracker calls
    `queue_exit_trigger(position, trigger_id, context)` which either:
      (a) schedules a delayed send for this position, or
      (b) appends to an already-scheduled send.

    The background flush task wakes up after the window expires and sends
    one message listing all triggers. Each trigger is also recorded in the
    position's `triggers_fired` array so it never fires twice.
    """

    pending: Dict[str, Dict[str, Any]] = field(default_factory=dict)
    locks: Dict[str, asyncio.Lock] = field(default_factory=dict)

    def _get_lock(self, pid: str) -> asyncio.Lock:
        if pid not in self.locks:
            self.locks[pid] = asyncio.Lock()
        return self.locks[pid]


_CONSOLIDATOR = _ExitConsolidator()


async def queue_exit_trigger(
    *,
    position: Dict[str, Any],
    trigger_id: str,
    context: Dict[str, Any],
) -> DispatchResult:
    """Enqueue one exit trigger for a position. If a consolidation window
    is already open for this position we just append; otherwise we open a
    new window and schedule a flush.

    The function returns immediately with a DispatchResult indicating queue
    state (`sent=False, reason="queued (consolidation Xs)"`). The actual
    Telegram send happens asynchronously when the window flushes.

    Args:
        position: dict row from positions_db (must include id, mint, ticker,
            entry_price, entry_ts, fees_buffer_pct).
        trigger_id: one of the keys in EXIT_TRIGGER_META.
        context: snapshot of current price + P&L numbers for rendering, e.g.
            {"current_price": 0.0042, "pnl_pct_net": -12.3,
             "elapsed_sec": 320}.
    """
    if not EXITS_ENABLED:
        return DispatchResult(sent=False, reason="exits disabled by env")
    if trigger_id not in EXIT_TRIGGER_META:
        return DispatchResult(sent=False, reason=f"unknown exit trigger {trigger_id}")
    if not EXITS_BOT_TOKEN or not EXITS_CHAT_ID:
        return DispatchResult(
            sent=False,
            reason="EXITS_BOT_TOKEN or EXITS_CHAT_ID not configured",
        )

    pid = position.get("id") or ""
    if not pid:
        return DispatchResult(sent=False, reason="position missing id")

    # Fire-once gate: record_trigger_fired returns False if it's already
    # been logged for this position. This is the durable de-dupe.
    newly_recorded = positions_db.record_trigger_fired(pid, trigger_id)
    if not newly_recorded:
        return DispatchResult(sent=False, reason="trigger already fired for position")

    lock = _CONSOLIDATOR._get_lock(pid)
    async with lock:
        pending = _CONSOLIDATOR.pending.get(pid)
        if pending is None:
            # Open a new consolidation window for this position.
            _CONSOLIDATOR.pending[pid] = {
                "position": position,
                "triggers": [(trigger_id, context)],
                "opened_at": time.time(),
            }
            asyncio.create_task(_flush_after_window(pid))
            return DispatchResult(
                sent=False,
                reason=f"queued (consolidation {int(EXIT_CONSOLIDATION_WINDOW_SEC)}s)",
            )
        # Append to an open window.
        pending["triggers"].append((trigger_id, context))
        return DispatchResult(sent=False, reason="merged into open consolidation window")


async def _flush_after_window(pid: str) -> None:
    """Sleep the consolidation window, then send the merged exit alert for
    the given position. Drains the pending entry before sending so any
    triggers arriving mid-flush get their own window."""
    try:
        await asyncio.sleep(EXIT_CONSOLIDATION_WINDOW_SEC)
    except asyncio.CancelledError:
        return

    lock = _CONSOLIDATOR._get_lock(pid)
    async with lock:
        pending = _CONSOLIDATOR.pending.pop(pid, None)
    if not pending:
        return

    triggers: List[Tuple[str, Dict[str, Any]]] = pending["triggers"]
    if not triggers:
        return
    position = pending["position"]

    # Pick the highest-priority trigger as the headline.
    ranked = sorted(
        triggers,
        key=lambda t: EXIT_TRIGGER_META[t[0]]["priority"],
        reverse=True,
    )
    headline_id, headline_ctx = ranked[0]

    # Synthetic trigger_type used for logging / cooldown bucket. If only one
    # trigger ended up in the window we use its id directly; if multiple, we
    # log under the synthetic "exit_consolidated" type to make filtering easy.
    log_trigger_type = headline_id if len(triggers) == 1 else "exit_consolidated"

    text = _render_exit_message(position, ranked)
    keyboard = _build_exit_keyboard(position)

    alert_id = alert_log.new_alert_id()
    sent_ok, msg_id, err = await _telegram_send(
        text=text,
        reply_markup=keyboard,
        disable_notification=False,  # all exit alerts are push
        bot_token=EXITS_BOT_TOKEN,
        chat_id=EXITS_CHAT_ID,
    )

    alert_log.record(
        alert_id=alert_id,
        mint=position.get("mint", ""),
        ticker=position.get("ticker"),
        trigger_type=log_trigger_type,
        severity="push",
        payload={
            "position_id": position.get("id"),
            "triggers": [t[0] for t in ranked],
            "context": [t[1] for t in ranked],
            "headline": headline_id,
        },
        sent_ok=sent_ok,
        telegram_msg_id=msg_id,
        error=err,
    )


def _render_exit_message(
    position: Dict[str, Any],
    ranked_triggers: List[Tuple[str, Dict[str, Any]]],
) -> str:
    """Build the HTML message body for an exit alert. Pure function (no IO)."""
    mint = position.get("mint", "")
    ticker = position.get("ticker") or _short_mint(mint)
    elabel = _html_escape(ticker)
    entry_price = position.get("entry_price") or 0.0
    entry_ts = position.get("entry_ts") or time.time()
    fees = position.get("fees_buffer_pct") or 0.0

    headline_id, headline_ctx = ranked_triggers[0]
    headline_meta = EXIT_TRIGGER_META[headline_id]

    current_price = headline_ctx.get("current_price")
    pnl_net = headline_ctx.get("pnl_pct_net")
    elapsed = headline_ctx.get("elapsed_sec")

    if len(ranked_triggers) == 1:
        title = f"{headline_meta['emoji']} EXIT \u2014 {ticker} ({headline_meta['short']})"
    else:
        extras = " + ".join(
            EXIT_TRIGGER_META[t[0]]["short"] for t in ranked_triggers[1:]
        )
        title = (
            f"{headline_meta['emoji']} EXIT \u2014 {ticker} "
            f"({headline_meta['short']} + {extras})"
        )

    lines = [headline_meta["detail"]]
    if len(ranked_triggers) > 1:
        lines.append("")
        lines.append("<b>Other triggers that fired in this window:</b>")
        for tid, _ in ranked_triggers[1:]:
            m = EXIT_TRIGGER_META[tid]
            lines.append(f"\u2022 {m['emoji']} {m['short']} \u2014 {m['detail']}")

    facts: List[str] = []
    if isinstance(entry_price, (int, float)) and entry_price > 0:
        facts.append(f"Entry: <code>{entry_price:.6g}</code>")
    if isinstance(current_price, (int, float)) and current_price > 0:
        facts.append(f"Now: <code>{current_price:.6g}</code>")
    if isinstance(pnl_net, (int, float)):
        facts.append(f"Net P&amp;L: <b>{pnl_net:+.1f}%</b> (after {fees:.1f}% fees)")
    if isinstance(elapsed, (int, float)):
        mins = int(elapsed) // 60
        secs = int(elapsed) % 60
        facts.append(f"Elapsed: {mins}m{secs:02d}s")

    body_parts = [f"<b>{elabel}</b> \u2014 exit signal", "<i>" + lines[0] + "</i>"]
    if facts:
        body_parts.append(" \u00b7 ".join(facts))
    if len(lines) > 1:
        body_parts.extend(lines[1:])

    chart = (
        f"https://dexscreener.com/solana/{position.get('pair_address')}"
        if position.get("pair_address")
        else f"https://dexscreener.com/solana/{mint}"
    )
    jupiter = f"https://jup.ag/swap/{mint}-SOL"  # SELL side prefilled
    photon = f"https://photon-sol.tinyastro.io/en/lp/{mint}"

    parts = [
        f"<b>{_html_escape(title)}</b>",
        "",
        "\n".join(body_parts),
        "",
        f'<a href="{chart}">Chart</a> \u00b7 <a href="{jupiter}">Sell on Jupiter</a> '
        f'\u00b7 <a href="{photon}">Photon</a>',
        "",
        f"<code>position:{_html_escape(position.get('id') or '')}</code>",
    ]
    return "\n".join(parts)


def _build_exit_keyboard(position: Dict[str, Any]) -> Dict[str, Any]:
    """Inline keyboard for the exit message. \"Close position\" wraps a
    server.py callback that flips status to closed and arms the re-entry
    guard. \"Snooze 15m\" suppresses further exit alerts for this position.
    """
    pid = (position.get("id") or "")[:48]
    return {
        "inline_keyboard": [
            [
                {"text": "\u2705 Close position", "callback_data": f"pos_close:{pid}"},
                {"text": "\U0001F507 Snooze 15m", "callback_data": f"pos_snooze:{pid}"},
            ],
        ]
    }
