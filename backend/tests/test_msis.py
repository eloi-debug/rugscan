"""Tests for F4 MSIS (MEV Sandwich Intensity Score) risk modifier.

V2 spec-aligned: bands are driven by ``sandwiched_volume_pct`` (the
percentage of SOL volume in the scan window that flowed through
detected sandwich triplets), not by raw incident count.

Spec thresholds:
  sandwiched_volume_pct >= 40%        → FAIL  (penalty 10)
  15% <= sandwiched_volume_pct < 40%  → WARN  (penalty 5)
  sandwiched_volume_pct < 15%         → PASS

Covers:
- Default-off
- Cold/blank cases (no key, no swaps, no clean swaps)
- Swap classification (buy / sell / ambiguous / pool-router)
- SOL value extraction (nativeTransfers + WSOL tokenTransfers)
- Sandwich detection algorithm (unchanged from V1)
- Spec-aligned band selection by sandwiched_volume_pct
- Cache behaviour
- HTTP failure paths
"""
from __future__ import annotations

import importlib
from typing import Any, Dict, List
from unittest import mock

import pytest


# ─── Reload helper ──────────────────────────────────────────────────────────


def _reload_msis(monkeypatch, **env: str):
    for k in [
        "MSIS_ENABLED", "MSIS_TX_WINDOW", "MSIS_SLOT_WINDOW", "MSIS_MAX_GAP",
        "MSIS_PCT_FAIL", "MSIS_PCT_WARN",
        "MSIS_PENALTY_FAIL", "MSIS_PENALTY_WARN", "MSIS_POOL_MIN_HITS",
        # Legacy V1 vars — deleted so they don't leak between tests.
        "MSIS_FAIL_COUNT", "MSIS_WARN_COUNT",
        "HELIUS_API_KEY",
    ]:
        monkeypatch.delenv(k, raising=False)
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    import services.msis as msis  # type: ignore
    importlib.reload(msis)
    msis._cache.clear()
    return msis


# ─── Helius response fixture helpers ────────────────────────────────────────


QUOTE = "So11111111111111111111111111111111111111112"  # WSOL
POOL = "POOL"


def _tx(sig: str, timestamp: int, slot: int,
        transfers: List[Dict[str, Any]],
        native_transfers: List[Dict[str, Any]] | None = None) -> Dict[str, Any]:
    out: Dict[str, Any] = {
        "signature": sig,
        "timestamp": timestamp,
        "slot": slot,
        "tokenTransfers": transfers,
    }
    if native_transfers is not None:
        out["nativeTransfers"] = native_transfers
    return out


def _buy(mint: str, buyer: str, pool: str = POOL) -> Dict[str, Any]:
    """A single 'buy' tokenTransfer of MINT from pool to buyer.

    The classifier sees pool as the AMM (passed in via the `pools` set
    at the tape level by `analyze`, or explicitly in unit tests).
    """
    return {"fromUserAccount": pool, "toUserAccount": buyer, "mint": mint}


def _sell(mint: str, seller: str, pool: str = POOL) -> Dict[str, Any]:
    return {"fromUserAccount": seller, "toUserAccount": pool, "mint": mint}


def _native_sol(user: str, lamports: int, direction: str = "out") -> Dict[str, Any]:
    """Build a nativeTransfers entry for ``lamports`` lamports moving
    from ``user`` (out) or to ``user`` (in). The MSIS SOL extractor sums
    |delta| so the direction is only cosmetic here.
    """
    if direction == "out":
        return {"fromUserAccount": user, "toUserAccount": POOL, "amount": lamports}
    return {"fromUserAccount": POOL, "toUserAccount": user, "amount": lamports}


def _sandwich_tx_set(mint: str, attacker: str, victim: str,
                     base_slot: int, base_ts: int,
                     a_buy_sol: float, victim_sol: float, a_sell_sol: float,
                     sig_prefix: str) -> List[Dict[str, Any]]:
    """Build the three Helius txs that constitute one sandwich incident,
    each with a native SOL leg so SOL volume tracking has data to sum.
    Returns chronologically-ordered list.
    """
    a_buy_lam   = int(a_buy_sol * 1_000_000_000)
    victim_lam  = int(victim_sol * 1_000_000_000)
    a_sell_lam  = int(a_sell_sol * 1_000_000_000)
    return [
        _tx(f"{sig_prefix}_a_buy", base_ts, base_slot,
            [_buy(mint, attacker)],
            native_transfers=[_native_sol(attacker, a_buy_lam, "out")]),
        _tx(f"{sig_prefix}_v_buy", base_ts, base_slot,
            [_buy(mint, victim)],
            native_transfers=[_native_sol(victim, victim_lam, "out")]),
        _tx(f"{sig_prefix}_a_sell", base_ts + 1, base_slot + 1,
            [_sell(mint, attacker)],
            native_transfers=[_native_sol(attacker, a_sell_lam, "in")]),
    ]


# ─── 1. Default-off ─────────────────────────────────────────────────────────


def test_disabled_by_default(monkeypatch):
    msis = _reload_msis(monkeypatch)
    assert msis.ENABLED is False
    out = msis.analyze("MintAnything")
    assert out["enabled"] is False
    assert out["penalty"] == 0
    assert out["skipped_reason"] == "disabled"


def test_explicit_disabled(monkeypatch):
    msis = _reload_msis(monkeypatch, MSIS_ENABLED="false")
    out = msis.analyze("Mint")
    assert out["enabled"] is False
    assert out["penalty"] == 0


# ─── 2. Skipped paths ───────────────────────────────────────────────────────


def test_no_api_key_skipped(monkeypatch):
    msis = _reload_msis(monkeypatch, MSIS_ENABLED="true")
    # No HELIUS_API_KEY set.
    out = msis.analyze("Mint")
    assert out["enabled"] is True
    assert out["skipped_reason"] == "no_helius_key"
    assert out["penalty"] == 0


def test_no_swaps_returned_skipped(monkeypatch):
    msis = _reload_msis(monkeypatch, MSIS_ENABLED="true", HELIUS_API_KEY="dummy")
    with mock.patch.object(msis, "_fetch_swap_tape", return_value=[]):
        out = msis.analyze("Mint")
    assert out["skipped_reason"] == "no_swaps_found"
    assert out["penalty"] == 0


def test_no_clean_swaps_skipped(monkeypatch):
    """All txs are pool→pool or ambiguous → no clean events to score."""
    msis = _reload_msis(monkeypatch, MSIS_ENABLED="true", HELIUS_API_KEY="dummy")
    mint = "M"
    txs = [
        # Pool→pool of mint = no user buyer/seller after dedup.
        _tx("s1", 100, 1000, [{"fromUserAccount": "P", "toUserAccount": "P",
                                "mint": mint}]),
        # Wallet appears as BOTH sender and receiver → ambiguous.
        _tx("s2", 200, 1001, [
            _buy(mint, "X"),
            _sell(mint, "X"),
        ]),
    ]
    with mock.patch.object(msis, "_fetch_swap_tape", return_value=txs):
        out = msis.analyze("Mint")
    assert out["skipped_reason"] == "no_clean_swaps"
    assert out["penalty"] == 0


# ─── 3. Swap classification ─────────────────────────────────────────────────


def test_classify_clean_buy(monkeypatch):
    msis = _reload_msis(monkeypatch, MSIS_ENABLED="true", HELIUS_API_KEY="d")
    tx = _tx("s", 10, 100, [_buy("MINT", "alice")])
    ev = msis._classify_swap(tx, "MINT", pools={POOL})
    # The new classifier returns sol_value as well; check structural fields.
    assert ev["wallet"] == "alice"
    assert ev["side"] == "buy"
    assert ev["slot"] == 100
    assert ev["timestamp"] == 10
    assert ev["signature"] == "s"
    assert "sol_value" in ev
    assert ev["sol_value"] == 0.0  # no SOL leg in this fixture


def test_classify_clean_sell(monkeypatch):
    msis = _reload_msis(monkeypatch, MSIS_ENABLED="true", HELIUS_API_KEY="d")
    tx = _tx("s", 10, 100, [_sell("MINT", "bob")])
    ev = msis._classify_swap(tx, "MINT", pools={POOL})
    assert ev["wallet"] == "bob"
    assert ev["side"] == "sell"


def test_classify_pool_to_pool_returns_none(monkeypatch):
    msis = _reload_msis(monkeypatch, MSIS_ENABLED="true", HELIUS_API_KEY="d")
    tx = _tx("s", 10, 100, [{"fromUserAccount": "P", "toUserAccount": "P",
                              "mint": "MINT"}])
    assert msis._classify_swap(tx, "MINT", pools={"P"}) is None


def test_classify_router_pattern_returns_none(monkeypatch):
    """Wallet sends OTHER mint in same tx → it's a router, not a user
    swap of MINT — skip."""
    msis = _reload_msis(monkeypatch, MSIS_ENABLED="true", HELIUS_API_KEY="d")
    tx = _tx("s", 10, 100, [
        # Looks like a buy of MINT by 'router'…
        _buy("MINT", "router"),
        # …but router also sends OTHER_MINT in the same tx → router pattern.
        {"fromUserAccount": "router", "toUserAccount": "P", "mint": "OTHER"},
    ])
    assert msis._classify_swap(tx, "MINT", pools={POOL}) is None


def test_classify_unrelated_mint_returns_none(monkeypatch):
    msis = _reload_msis(monkeypatch, MSIS_ENABLED="true", HELIUS_API_KEY="d")
    tx = _tx("s", 10, 100, [_buy("OTHER", "alice")])
    assert msis._classify_swap(tx, "MINT", pools={POOL}) is None


# ─── 3b. SOL value extraction ───────────────────────────────────────────────


def test_sol_value_from_native_transfers(monkeypatch):
    msis = _reload_msis(monkeypatch, MSIS_ENABLED="true")
    # 1.5 SOL = 1_500_000_000 lamports
    tx = _tx("s", 10, 100, [_buy("MINT", "alice")],
             native_transfers=[_native_sol("alice", 1_500_000_000, "out")])
    sol = msis._sol_value_of(tx, "alice")
    assert sol == pytest.approx(1.5, rel=1e-6)


def test_sol_value_from_wsol_token_transfers(monkeypatch):
    """When the swap routes through WSOL wrapping, the SOL leg shows up in
    tokenTransfers as the wrapped-SOL mint, not in nativeTransfers."""
    msis = _reload_msis(monkeypatch, MSIS_ENABLED="true")
    tx = _tx("s", 10, 100, [
        _buy("MINT", "alice"),
        {"fromUserAccount": "alice", "toUserAccount": POOL,
         "mint": QUOTE, "tokenAmount": 0.75},
    ])
    sol = msis._sol_value_of(tx, "alice")
    assert sol == pytest.approx(0.75, rel=1e-6)


def test_sol_value_returns_zero_for_unrelated_wallet(monkeypatch):
    """Native transfers between OTHER wallets must not count toward this
    user's SOL value."""
    msis = _reload_msis(monkeypatch, MSIS_ENABLED="true")
    tx = _tx("s", 10, 100, [_buy("MINT", "alice")],
             native_transfers=[_native_sol("bob", 5_000_000_000, "out")])
    assert msis._sol_value_of(tx, "alice") == 0.0


def test_sol_value_handles_missing_native_section(monkeypatch):
    msis = _reload_msis(monkeypatch, MSIS_ENABLED="true")
    tx = _tx("s", 10, 100, [_buy("MINT", "alice")])  # no nativeTransfers key
    assert msis._sol_value_of(tx, "alice") == 0.0


# ─── 4. Sandwich detection ──────────────────────────────────────────────────


def _events(*items):
    """Build a chronologically-sorted list of swap events from compact
    (wallet, side, slot, sig, sol_value) tuples. sol_value is optional
    (defaults to 0.0) so existing detection tests still work."""
    out: List[Dict[str, Any]] = []
    for item in items:
        if len(item) == 4:
            w, s, slot, sig = item
            sol = 0.0
        else:
            w, s, slot, sig, sol = item
        out.append({
            "wallet": w, "side": s, "slot": slot, "timestamp": slot,
            "signature": sig, "sol_value": sol,
        })
    return out


def test_detect_single_clean_sandwich(monkeypatch):
    msis = _reload_msis(
        monkeypatch, MSIS_ENABLED="true",
        MSIS_SLOT_WINDOW="2", MSIS_MAX_GAP="4",
    )
    events = _events(
        ("attacker", "buy",  100, "a_buy"),
        ("victim",   "buy",  100, "v_buy", 1.0),
        ("attacker", "sell", 101, "a_sell"),
    )
    incidents = msis._detect_sandwiches(events)
    assert len(incidents) == 1
    inc = incidents[0]
    assert inc["attacker"] == "attacker"
    assert inc["victim"] == "victim"
    assert inc["slot_buy"] == 100
    assert inc["slot_sell"] == 101
    # Victim SOL is captured so analyze() can sum it for sandwiched_sol.
    assert inc["victim_sol"] == pytest.approx(1.0)


def test_no_victim_no_incident(monkeypatch):
    """Attacker buys + sells with NO other wallet between → not a sandwich."""
    msis = _reload_msis(monkeypatch, MSIS_ENABLED="true", MSIS_SLOT_WINDOW="2")
    events = _events(
        ("attacker", "buy",  100, "a_buy"),
        ("attacker", "sell", 101, "a_sell"),
    )
    assert msis._detect_sandwiches(events) == []


def test_slot_window_exceeded(monkeypatch):
    """Sell happens but >SLOT_WINDOW slots later → not a sandwich."""
    msis = _reload_msis(monkeypatch, MSIS_ENABLED="true", MSIS_SLOT_WINDOW="2")
    events = _events(
        ("attacker", "buy",  100, "a_buy"),
        ("victim",   "buy",  101, "v_buy"),
        ("attacker", "sell", 105, "a_sell"),  # 5 slots later → too late
    )
    assert msis._detect_sandwiches(events) == []


def test_max_gap_exceeded(monkeypatch):
    """Sell is within slot window but too many ordinal events apart."""
    msis = _reload_msis(
        monkeypatch, MSIS_ENABLED="true",
        MSIS_SLOT_WINDOW="2", MSIS_MAX_GAP="2",
    )
    # 5 events between buy(100) and sell(101) — MAX_GAP=2 means only
    # the next 2 events are considered.
    events = _events(
        ("attacker", "buy",  100, "a_buy"),
        ("noise1",   "buy",  100, "n1"),
        ("noise2",   "buy",  100, "n2"),
        ("noise3",   "buy",  100, "n3"),
        ("victim",   "buy",  101, "v_buy"),
        ("attacker", "sell", 101, "a_sell"),
    )
    assert msis._detect_sandwiches(events) == []


def test_three_incidents_detected(monkeypatch):
    msis = _reload_msis(
        monkeypatch, MSIS_ENABLED="true", HELIUS_API_KEY="d",
        MSIS_SLOT_WINDOW="2",
    )
    # Three independent sandwiches at slots 100/200/300.
    events: List[Dict[str, Any]] = []
    for base, sig in [(100, "x"), (200, "y"), (300, "z")]:
        events += _events(
            ("attacker", "buy",  base,     f"{sig}_a_buy"),
            ("victim",   "buy",  base,     f"{sig}_v_buy", 1.0),
            ("attacker", "sell", base + 1, f"{sig}_a_sell"),
        )
    incidents = msis._detect_sandwiches(events)
    assert len(incidents) == 3


def test_each_attacker_buy_counts_once(monkeypatch):
    """If the same attacker BUY could pair with multiple sells, we only
    count one incident per buy."""
    msis = _reload_msis(monkeypatch, MSIS_ENABLED="true", MSIS_SLOT_WINDOW="3")
    events = _events(
        ("attacker", "buy",  100, "a_buy"),
        ("victim",   "buy",  100, "v1_buy"),
        ("attacker", "sell", 101, "a_sell1"),
        # A second sell would also be in-window but shouldn't double-count.
        ("victim2",  "buy",  101, "v2_buy"),
        ("attacker", "sell", 102, "a_sell2"),
    )
    incidents = msis._detect_sandwiches(events)
    assert len(incidents) == 1  # only the first attacker buy counts


# ─── 5. Spec-aligned band selection by sandwiched_volume_pct ────────────────


def test_fail_band_high_sandwich_volume_pct(monkeypatch):
    """Single sandwich whose victim SOL is ≥40% of total SOL → FAIL.

    Tape: 1 attacker buy (1 SOL), 1 victim buy (10 SOL), 1 attacker sell
    (1 SOL), plus 2 unrelated buys (2 SOL each) = 18 SOL total. Victim
    SOL (10) / 18 = 55.5% → FAIL.
    """
    msis = _reload_msis(
        monkeypatch, MSIS_ENABLED="true", HELIUS_API_KEY="d",
        MSIS_SLOT_WINDOW="2",
        MSIS_PCT_FAIL="40", MSIS_PCT_WARN="15",
        MSIS_PENALTY_FAIL="10", MSIS_PENALTY_WARN="5",
    )
    mint = "MINT"
    raw: List[Dict[str, Any]] = []
    raw += _sandwich_tx_set(mint, "wA", "wV", 100, 100,
                             a_buy_sol=1.0, victim_sol=10.0, a_sell_sol=1.0,
                             sig_prefix="s1")
    # Two unrelated buys at later slots, well outside any sandwich window.
    raw.append(_tx("u1", 500, 500, [_buy(mint, "outsider1")],
                   native_transfers=[_native_sol("outsider1", 2_000_000_000)]))
    raw.append(_tx("u2", 600, 600, [_buy(mint, "outsider2")],
                   native_transfers=[_native_sol("outsider2", 2_000_000_000)]))
    with mock.patch.object(msis, "_fetch_swap_tape", return_value=raw):
        out = msis.analyze(mint)
    assert out["band"] == "FAIL"
    assert out["penalty"] == 10
    assert out["ok"] is False
    assert out["details"]["incidents"] == 1
    assert out["details"]["sandwiched_volume_pct"] >= 40.0
    # Sanity: sandwiched_sol should equal the victim's SOL (~10).
    assert out["details"]["sandwiched_sol"] == pytest.approx(10.0, rel=1e-3)


def test_warn_band_medium_sandwich_volume_pct(monkeypatch):
    """Sandwich whose victim SOL is between 15% and 40% of total → WARN.

    Tape: victim is 2 SOL out of 10 SOL total → 20% → WARN.
    """
    msis = _reload_msis(
        monkeypatch, MSIS_ENABLED="true", HELIUS_API_KEY="d",
        MSIS_SLOT_WINDOW="2",
        MSIS_PCT_FAIL="40", MSIS_PCT_WARN="15",
        MSIS_PENALTY_FAIL="10", MSIS_PENALTY_WARN="5",
    )
    mint = "MINT"
    raw: List[Dict[str, Any]] = []
    raw += _sandwich_tx_set(mint, "wA", "wV", 100, 100,
                             a_buy_sol=1.0, victim_sol=2.0, a_sell_sol=1.0,
                             sig_prefix="s1")
    # Add six unrelated buys at later slots so total ≈ 10 SOL.
    for idx in range(6):
        raw.append(_tx(
            f"u{idx}", 500 + idx, 500 + idx,
            [_buy(mint, f"outsider{idx}")],
            native_transfers=[_native_sol(f"outsider{idx}", 1_000_000_000)],
        ))
    with mock.patch.object(msis, "_fetch_swap_tape", return_value=raw):
        out = msis.analyze(mint)
    assert out["band"] == "WARN"
    assert out["penalty"] == 5
    pct = out["details"]["sandwiched_volume_pct"]
    assert 15.0 <= pct < 40.0


def test_pass_band_low_sandwich_volume_pct(monkeypatch):
    """Clean tape with no sandwiches → 0% sandwiched volume → PASS."""
    msis = _reload_msis(
        monkeypatch, MSIS_ENABLED="true", HELIUS_API_KEY="d",
        MSIS_SLOT_WINDOW="2",
    )
    mint = "MINT"
    raw = [
        _tx("b1", 100, 100, [_buy(mint, "alice")],
            native_transfers=[_native_sol("alice", 1_000_000_000)]),
        _tx("b2", 101, 101, [_buy(mint, "bob")],
            native_transfers=[_native_sol("bob", 1_000_000_000)]),
        _tx("b3", 102, 102, [_buy(mint, "carol")],
            native_transfers=[_native_sol("carol", 1_000_000_000)]),
    ]
    with mock.patch.object(msis, "_fetch_swap_tape", return_value=raw):
        out = msis.analyze(mint)
    assert out["band"] == "PASS"
    assert out["penalty"] == 0
    assert out["ok"] is True
    assert out["details"]["incidents"] == 0
    assert out["details"]["sandwiched_volume_pct"] == 0.0
    assert out["details"]["sample_incident"] is None


def test_pass_band_small_sandwich_below_threshold(monkeypatch):
    """A tiny sandwich (e.g. 1 SOL victim out of 50 SOL total = 2%) is
    still PASS — sandwich exists but isn't intensity-driven enough to
    warrant a penalty per spec."""
    msis = _reload_msis(
        monkeypatch, MSIS_ENABLED="true", HELIUS_API_KEY="d",
        MSIS_SLOT_WINDOW="2",
        MSIS_PCT_FAIL="40", MSIS_PCT_WARN="15",
    )
    mint = "MINT"
    raw: List[Dict[str, Any]] = []
    raw += _sandwich_tx_set(mint, "wA", "wV", 100, 100,
                             a_buy_sol=0.5, victim_sol=1.0, a_sell_sol=0.5,
                             sig_prefix="s1")
    # 48 SOL of clean unrelated buys → sandwiched_volume_pct ≈ 1/50 = 2%.
    for idx in range(48):
        raw.append(_tx(
            f"u{idx}", 500 + idx, 500 + idx,
            [_buy(mint, f"outsider{idx}")],
            native_transfers=[_native_sol(f"outsider{idx}", 1_000_000_000)],
        ))
    with mock.patch.object(msis, "_fetch_swap_tape", return_value=raw):
        out = msis.analyze(mint)
    assert out["band"] == "PASS"
    assert out["penalty"] == 0
    # Incident IS detected, just not enough volume share to band.
    assert out["details"]["incidents"] == 1
    assert out["details"]["sandwiched_volume_pct"] < 15.0


def test_zero_total_sol_passes_safely(monkeypatch):
    """If the tape has zero SOL leg anywhere (e.g. all USDC-quoted),
    sandwiched_volume_pct is 0% by definition → PASS without raising.
    Needs ≥ POOL_MIN_HITS swaps touching POOL for pool detection."""
    msis = _reload_msis(monkeypatch, MSIS_ENABLED="true", HELIUS_API_KEY="d")
    mint = "MINT"
    # Four buys through the same pool — none of which carry a native
    # SOL transfer or a WSOL token transfer, so total_sol stays at 0.
    raw = [
        _tx("b1", 100, 100, [_buy(mint, "alice")]),
        _tx("b2", 101, 101, [_buy(mint, "bob")]),
        _tx("b3", 102, 102, [_buy(mint, "carol")]),
        _tx("b4", 103, 103, [_buy(mint, "dave")]),
    ]
    with mock.patch.object(msis, "_fetch_swap_tape", return_value=raw):
        out = msis.analyze(mint)
    assert out["band"] == "PASS"
    assert out["details"]["sandwiched_volume_pct"] == 0.0
    assert out["details"]["total_sol"] == 0.0


def test_result_payload_includes_spec_metric_fields(monkeypatch):
    """Confirm the payload exposes sandwiched_volume_pct + supporting
    SOL totals so the Telegram renderer can show the spec-aligned line."""
    msis = _reload_msis(
        monkeypatch, MSIS_ENABLED="true", HELIUS_API_KEY="d",
        MSIS_SLOT_WINDOW="2",
    )
    mint = "MINT"
    raw = _sandwich_tx_set(mint, "wA", "wV", 100, 100,
                            a_buy_sol=1.0, victim_sol=5.0, a_sell_sol=1.0,
                            sig_prefix="s1")
    with mock.patch.object(msis, "_fetch_swap_tape", return_value=raw):
        out = msis.analyze(mint)
    details = out["details"]
    # New spec-aligned fields.
    assert "sandwiched_volume_pct" in details
    assert "sandwiched_sol" in details
    assert "total_sol" in details
    # Legacy diagnostic fields retained.
    assert "incidents" in details
    assert "attacker_wallets" in details
    assert "sample_incident" in details


# ─── 6. Cache ───────────────────────────────────────────────────────────────


def test_analyze_caches_result(monkeypatch):
    msis = _reload_msis(monkeypatch, MSIS_ENABLED="true", HELIUS_API_KEY="d")
    call_count = {"n": 0}

    def counting_fetch(mint: str, limit: int):
        call_count["n"] += 1
        return []

    with mock.patch.object(msis, "_fetch_swap_tape", side_effect=counting_fetch):
        msis.analyze("M")
        msis.analyze("M")
        msis.analyze("M")
    assert call_count["n"] == 1


# ─── 7. HTTP failure paths ─────────────────────────────────────────────────


def test_fetch_swap_tape_http_error(monkeypatch):
    msis = _reload_msis(monkeypatch, MSIS_ENABLED="true", HELIUS_API_KEY="d")

    class FailingClient:
        def __init__(self, **kw): pass
        def __enter__(self): return self
        def __exit__(self, *a): pass
        def get(self, url, params=None):
            import httpx
            raise httpx.HTTPError("network down")

    with mock.patch.object(msis.httpx, "Client", FailingClient):
        assert msis._fetch_swap_tape("MINT", 100) == []


def test_fetch_swap_tape_non_200(monkeypatch):
    msis = _reload_msis(monkeypatch, MSIS_ENABLED="true", HELIUS_API_KEY="d")

    class FakeResp:
        status_code = 429
        def json(self): return []

    class FakeClient:
        def __init__(self, **kw): pass
        def __enter__(self): return self
        def __exit__(self, *a): pass
        def get(self, url, params=None): return FakeResp()

    with mock.patch.object(msis.httpx, "Client", FakeClient):
        assert msis._fetch_swap_tape("MINT", 100) == []


def test_fetch_swap_tape_no_api_key(monkeypatch):
    msis = _reload_msis(monkeypatch, MSIS_ENABLED="true")  # no key
    assert msis._fetch_swap_tape("MINT", 100) == []


# ─── 8. Spec-name + deprecation ─────────────────────────────────────────────


def test_module_docstring_spec_name(monkeypatch):
    """Lock in the spec-correct module name in the docstring so the
    'MEV Sandwich Intensity Score' rename doesn't regress."""
    import services.msis as msis  # type: ignore
    importlib.reload(msis)
    assert "MEV Sandwich Intensity Score" in (msis.__doc__ or "")


def test_legacy_count_envs_are_ignored_not_fatal(monkeypatch):
    """If a stale VM still has MSIS_FAIL_COUNT/MSIS_WARN_COUNT in env,
    the module must still load and run — the legacy vars are ignored
    after a one-shot DeprecationWarning."""
    import warnings as _w
    with _w.catch_warnings(record=True):
        _w.simplefilter("always")
        msis = _reload_msis(
            monkeypatch,
            MSIS_ENABLED="true", HELIUS_API_KEY="d",
            MSIS_FAIL_COUNT="3", MSIS_WARN_COUNT="1",
        )
    # Module still loaded successfully.
    assert msis.ENABLED is True
    # The new spec-aligned env-driven thresholds are present.
    assert msis.PCT_FAIL == 40.0
    assert msis.PCT_WARN == 15.0
