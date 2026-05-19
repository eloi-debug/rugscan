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

# Global kill-switch. Set to "false" to keep the analyzer running but
# silently drop all outbound Telegram traffic. The watcher UI still works.
ALERTS_ENABLED = os.environ.get("ALERTS_ENABLED", "true").strip().lower() != "false"

# Per-mint cooldown per trigger type (seconds). Locked at 15 min in the spec.
COOLDOWN_SECONDS = int(os.environ.get("WATCHLIST_ALERT_COOLDOWN_SECONDS", "900"))

# Telegram send retries on transient errors.
SEND_RETRIES = 3
SEND_RETRY_BACKOFF = 1.5  # seconds; multiplied by attempt number

TELEGRAM_API = "https://api.telegram.org/bot{token}/sendMessage"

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
) -> Tuple[bool, Optional[int], Optional[str]]:
    """POST to sendMessage with bounded retry. Returns (ok, msg_id, error)."""
    url = TELEGRAM_API.format(token=WATCHLIST_BOT_TOKEN)
    body = {
        "chat_id": WATCHLIST_CHAT_ID,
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
