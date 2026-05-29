"""Tests for F4 MSIS (MEV Sandwich Index Score) risk modifier.

Covers:
- Default-off
- Cold/blank cases (no key, no swaps, no clean swaps)
- Swap classification (buy / sell / ambiguous / pool-router)
- Sandwich detection algorithm
- FAIL / WARN / PASS bands
- Cache behaviour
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
        "MSIS_FAIL_COUNT", "MSIS_WARN_COUNT", "MSIS_PENALTY_FAIL",
        "MSIS_PENALTY_WARN", "MSIS_POOL_MIN_HITS", "HELIUS_API_KEY",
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
        transfers: List[Dict[str, Any]]) -> Dict[str, Any]:
    return {
        "signature": sig,
        "timestamp": timestamp,
        "slot": slot,
        "tokenTransfers": transfers,
    }


def _buy(mint: str, buyer: str, pool: str = POOL) -> Dict[str, Any]:
    """A single 'buy' tokenTransfer of MINT from pool to buyer.

    The classifier sees pool as the AMM (passed in via the `pools` set
    at the tape level by `analyze`, or explicitly in unit tests).
    """
    return {"fromUserAccount": pool, "toUserAccount": buyer, "mint": mint}


def _sell(mint: str, seller: str, pool: str = POOL) -> Dict[str, Any]:
    return {"fromUserAccount": seller, "toUserAccount": pool, "mint": mint}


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
    assert ev == {
        "wallet": "alice", "side": "buy", "slot": 100,
        "timestamp": 10, "signature": "s",
    }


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


# ─── 4. Sandwich detection ──────────────────────────────────────────────────


def _events(*items):
    """Build a chronologically-sorted list of swap events from compact
    (wallet, side, slot, sig) tuples."""
    return [
        {"wallet": w, "side": s, "slot": slot, "timestamp": slot,
         "signature": sig}
        for (w, s, slot, sig) in items
    ]


def test_detect_single_clean_sandwich(monkeypatch):
    msis = _reload_msis(
        monkeypatch, MSIS_ENABLED="true",
        MSIS_SLOT_WINDOW="2", MSIS_MAX_GAP="4",
    )
    events = _events(
        ("attacker", "buy",  100, "a_buy"),
        ("victim",   "buy",  100, "v_buy"),
        ("attacker", "sell", 101, "a_sell"),
    )
    incidents = msis._detect_sandwiches(events)
    assert len(incidents) == 1
    inc = incidents[0]
    assert inc["attacker"] == "attacker"
    assert inc["victim"] == "victim"
    assert inc["slot_buy"] == 100
    assert inc["slot_sell"] == 101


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


def test_three_incidents_trigger_fail(monkeypatch):
    msis = _reload_msis(
        monkeypatch, MSIS_ENABLED="true", HELIUS_API_KEY="d",
        MSIS_SLOT_WINDOW="2", MSIS_FAIL_COUNT="3", MSIS_WARN_COUNT="1",
    )
    # Three independent sandwiches at slots 100/200/300.
    events: List[Dict[str, Any]] = []
    for base, sig in [(100, "x"), (200, "y"), (300, "z")]:
        events += _events(
            ("attacker", "buy",  base,     f"{sig}_a_buy"),
            ("victim",   "buy",  base,     f"{sig}_v_buy"),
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


# ─── 5. End-to-end band selection ───────────────────────────────────────────


def test_fail_band_end_to_end(monkeypatch):
    msis = _reload_msis(
        monkeypatch, MSIS_ENABLED="true", HELIUS_API_KEY="d",
        MSIS_SLOT_WINDOW="2", MSIS_FAIL_COUNT="3", MSIS_WARN_COUNT="1",
        MSIS_PENALTY_FAIL="10", MSIS_PENALTY_WARN="5",
    )
    mint = "MINT"
    # Build 3 sandwich incidents as raw Helius txs.
    raw: List[Dict[str, Any]] = []
    for base, attacker in [(100, "wA"), (200, "wB"), (300, "wC")]:
        raw.append(_tx(f"{attacker}_buy",  base,     base,     [_buy(mint, attacker)]))
        raw.append(_tx(f"v_{base}_buy",     base,     base,     [_buy(mint, f"victim{base}")]))
        raw.append(_tx(f"{attacker}_sell", base + 1, base + 1, [_sell(mint, attacker)]))
    with mock.patch.object(msis, "_fetch_swap_tape", return_value=raw):
        out = msis.analyze(mint)
    assert out["band"] == "FAIL"
    assert out["penalty"] == 10
    assert out["ok"] is False
    assert out["details"]["incidents"] == 3
    assert sorted(out["details"]["attacker_wallets"]) == ["wA", "wB", "wC"]
    assert out["details"]["sample_incident"]["attacker"] == "wA"


def test_warn_band_end_to_end(monkeypatch):
    msis = _reload_msis(
        monkeypatch, MSIS_ENABLED="true", HELIUS_API_KEY="d",
        MSIS_SLOT_WINDOW="2", MSIS_FAIL_COUNT="3", MSIS_WARN_COUNT="1",
        MSIS_PENALTY_FAIL="10", MSIS_PENALTY_WARN="5",
    )
    mint = "MINT"
    raw = [
        _tx("a_buy",  100, 100, [_buy(mint, "wA")]),
        _tx("v_buy",  100, 100, [_buy(mint, "wV")]),
        _tx("a_sell", 101, 101, [_sell(mint, "wA")]),
    ]
    with mock.patch.object(msis, "_fetch_swap_tape", return_value=raw):
        out = msis.analyze(mint)
    assert out["band"] == "WARN"
    assert out["penalty"] == 5
    assert out["details"]["incidents"] == 1


def test_pass_band_end_to_end(monkeypatch):
    msis = _reload_msis(
        monkeypatch, MSIS_ENABLED="true", HELIUS_API_KEY="d",
        MSIS_SLOT_WINDOW="2", MSIS_FAIL_COUNT="3", MSIS_WARN_COUNT="1",
    )
    mint = "MINT"
    # Clean tape: 3 distinct buyers, no sandwich.
    raw = [
        _tx("b1", 100, 100, [_buy(mint, "alice")]),
        _tx("b2", 101, 101, [_buy(mint, "bob")]),
        _tx("b3", 102, 102, [_buy(mint, "carol")]),
    ]
    with mock.patch.object(msis, "_fetch_swap_tape", return_value=raw):
        out = msis.analyze(mint)
    assert out["band"] == "PASS"
    assert out["penalty"] == 0
    assert out["ok"] is True
    assert out["details"]["incidents"] == 0
    assert out["details"]["sample_incident"] is None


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
