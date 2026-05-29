"""Tests for F2 CEBER risk modifier.

Covers:
- Default-off behaviour (byte-identical legacy contract)
- Cold-start (insufficient_history)
- Overlap math for FAIL / WARN / PASS bands
- Digest DB read path (with a temp digest.db fixture)
- Helius wallet extraction (mocked)
- Fail-soft on every error path
- Idempotent cohort recording
"""
from __future__ import annotations

import importlib
import os
import sqlite3
import tempfile
import time
from pathlib import Path
from typing import Any, Dict, List
from unittest import mock

import pytest


# --- Fixtures --------------------------------------------------------------


def _reload_ceber(monkeypatch, **env: str):
    """Reload the ceber module with the given env vars applied. Lets us
    flip ENABLED / threshold knobs per-test without polluting global state."""
    # Always clear feature flags before reload so tests are deterministic.
    for k in [
        "CEBER_ENABLED", "CEBER_BUYERS_PER_TOKEN", "CEBER_MIN_RUG_COHORTS",
        "CEBER_FAIL_PCT", "CEBER_WARN_PCT", "CEBER_DB_PATH", "DIGEST_DB_PATH",
        "CEBER_RUG_PCT_THRESHOLD", "CEBER_RUG_MIN_AGE_HOURS", "HELIUS_API_KEY",
    ]:
        monkeypatch.delenv(k, raising=False)
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    import services.ceber as ceber  # type: ignore
    importlib.reload(ceber)
    # Reset in-process cache so tests don't see each other's results.
    ceber._cache.clear()
    return ceber


@pytest.fixture
def tmp_ceber_db(tmp_path):
    return str(tmp_path / "ceber.db")


@pytest.fixture
def tmp_digest_db(tmp_path):
    """Build a fresh digest.db with the schema digest expects, populate
    with 5 rugged + 2 surviving Solana alerts. Returns the path."""
    p = tmp_path / "digest.db"
    con = sqlite3.connect(str(p))
    con.executescript("""
        CREATE TABLE alerts (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            detected_at TEXT NOT NULL,
            chain TEXT NOT NULL,
            token_address TEXT NOT NULL,
            entry_price REAL
        );
        CREATE TABLE token_snapshots (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            alert_id INTEGER NOT NULL,
            taken_at TEXT NOT NULL,
            price_usd REAL,
            pct_change_from_entry REAL
        );
    """)
    # Use a detected_at 48h in the past so RUG_MIN_AGE_HOURS=24 is satisfied.
    past = time.strftime(
        "%Y-%m-%dT%H:%M:%S", time.gmtime(time.time() - 48 * 3600))
    now  = time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime())
    # 5 rugged tokens (pct = -90 to -85)
    for i in range(5):
        cur = con.execute(
            "INSERT INTO alerts(detected_at, chain, token_address, entry_price) "
            "VALUES (?, 'solana', ?, 1.0)",
            (past, f"RUG{i:02d}xxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx"),
        )
        con.execute(
            "INSERT INTO token_snapshots(alert_id, taken_at, price_usd, pct_change_from_entry) "
            "VALUES (?, ?, 0.05, ?)",
            (cur.lastrowid, now, -85 - i),
        )
    # 2 survivors (pct = +20, +50)
    for i, pct in enumerate([20, 50]):
        cur = con.execute(
            "INSERT INTO alerts(detected_at, chain, token_address, entry_price) "
            "VALUES (?, 'solana', ?, 1.0)",
            (past, f"SURV{i:01d}xxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx"),
        )
        con.execute(
            "INSERT INTO token_snapshots(alert_id, taken_at, price_usd, pct_change_from_entry) "
            "VALUES (?, ?, ?, ?)",
            (cur.lastrowid, now, 1.2 if pct == 20 else 1.5, pct),
        )
    con.commit()
    con.close()
    return str(p)


# --- 1. Default-off behaviour --------------------------------------------


def test_disabled_by_default(monkeypatch, tmp_ceber_db):
    """With no env vars set, ENABLED=False and analyze() returns the
    'disabled' shape with penalty=0 and no Helius call."""
    ceber = _reload_ceber(monkeypatch, CEBER_DB_PATH=tmp_ceber_db)
    assert ceber.ENABLED is False
    out = ceber.analyze("AnyMintAddressxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx")
    assert out["enabled"] is False
    assert out["penalty"] == 0
    assert out["band"] is None
    assert out["skipped_reason"] == "disabled"


def test_explicit_disabled(monkeypatch, tmp_ceber_db):
    ceber = _reload_ceber(
        monkeypatch, CEBER_ENABLED="false", CEBER_DB_PATH=tmp_ceber_db,
    )
    out = ceber.analyze("Anyxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx")
    assert out["enabled"] is False
    assert out["penalty"] == 0


# --- 2. Cold start --------------------------------------------------------


def test_cold_start_returns_insufficient_history(monkeypatch, tmp_ceber_db):
    ceber = _reload_ceber(
        monkeypatch,
        CEBER_ENABLED="true",
        CEBER_DB_PATH=tmp_ceber_db,
        CEBER_MIN_RUG_COHORTS="25",
    )
    out = ceber.analyze("Newxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx")
    assert out["enabled"] is True
    assert out["band"] is None
    assert out["penalty"] == 0
    assert out["skipped_reason"] == "insufficient_history"
    assert out["details"]["rugged_cohorts_compared"] == 0
    assert out["details"]["min_required"] == 25


# --- 3. Overlap math: PASS / WARN / FAIL ----------------------------------


def _seed_cohorts(ceber, n_tokens: int, wallets_per_token: int = 20,
                  wallet_prefix: str = "w") -> List[str]:
    """Seed the DB with n_tokens rugged cohorts. Returns the FIRST cohort
    so a test can probe specific wallets."""
    first_cohort: List[str] = []
    for ti in range(n_tokens):
        wallets = [f"{wallet_prefix}{ti}_{wi}" for wi in range(wallets_per_token)]
        if ti == 0:
            first_cohort = wallets
        ceber._record_rug_cohort(f"tok{ti:03d}", wallets, digest_alert_id=ti)
    return first_cohort


def test_overlap_fail_band(monkeypatch, tmp_ceber_db):
    """≥30% overlap → FAIL → penalty 15."""
    ceber = _reload_ceber(
        monkeypatch,
        CEBER_ENABLED="true",
        CEBER_DB_PATH=tmp_ceber_db,
        CEBER_MIN_RUG_COHORTS="3",
        HELIUS_API_KEY="dummy",
        CEBER_BUYERS_PER_TOKEN="10",
    )
    cohort0 = _seed_cohorts(ceber, n_tokens=5, wallets_per_token=20)
    # New mint's first 10 buyers: 4 overlap (40%) with rug cohort 0, rest are unique.
    new_buyers = cohort0[:4] + [f"fresh_{i}" for i in range(6)]
    with mock.patch.object(ceber, "_fetch_early_buyers", return_value=new_buyers):
        out = ceber.analyze("MintFail")
    assert out["band"] == "FAIL"
    assert out["penalty"] == 15
    assert out["ok"] is False
    assert out["details"]["overlap_count"] == 4
    assert out["details"]["buyers_sampled"] == 10
    assert out["details"]["overlap_pct"] == 40.0
    assert "tok000" in out["details"]["matched_rugs"]


def test_overlap_warn_band(monkeypatch, tmp_ceber_db):
    """15-30% overlap → WARN → penalty 7."""
    ceber = _reload_ceber(
        monkeypatch,
        CEBER_ENABLED="true",
        CEBER_DB_PATH=tmp_ceber_db,
        CEBER_MIN_RUG_COHORTS="3",
        HELIUS_API_KEY="dummy",
        CEBER_BUYERS_PER_TOKEN="10",
    )
    cohort0 = _seed_cohorts(ceber, n_tokens=5, wallets_per_token=20)
    # 2/10 = 20% overlap
    new_buyers = cohort0[:2] + [f"fresh_{i}" for i in range(8)]
    with mock.patch.object(ceber, "_fetch_early_buyers", return_value=new_buyers):
        out = ceber.analyze("MintWarn")
    assert out["band"] == "WARN"
    assert out["penalty"] == 7
    assert out["details"]["overlap_pct"] == 20.0


def test_overlap_pass_band(monkeypatch, tmp_ceber_db):
    """<15% overlap → PASS → penalty 0."""
    ceber = _reload_ceber(
        monkeypatch,
        CEBER_ENABLED="true",
        CEBER_DB_PATH=tmp_ceber_db,
        CEBER_MIN_RUG_COHORTS="3",
        HELIUS_API_KEY="dummy",
        CEBER_BUYERS_PER_TOKEN="10",
    )
    cohort0 = _seed_cohorts(ceber, n_tokens=5, wallets_per_token=20)
    # 1/10 = 10% overlap
    new_buyers = cohort0[:1] + [f"fresh_{i}" for i in range(9)]
    with mock.patch.object(ceber, "_fetch_early_buyers", return_value=new_buyers):
        out = ceber.analyze("MintPass")
    assert out["band"] == "PASS"
    assert out["penalty"] == 0
    assert out["ok"] is True
    assert out["details"]["overlap_pct"] == 10.0


def test_zero_overlap_is_pass(monkeypatch, tmp_ceber_db):
    ceber = _reload_ceber(
        monkeypatch,
        CEBER_ENABLED="true",
        CEBER_DB_PATH=tmp_ceber_db,
        CEBER_MIN_RUG_COHORTS="3",
        HELIUS_API_KEY="dummy",
        CEBER_BUYERS_PER_TOKEN="10",
    )
    _seed_cohorts(ceber, n_tokens=5, wallets_per_token=20)
    with mock.patch.object(
        ceber, "_fetch_early_buyers",
        return_value=[f"unique_{i}" for i in range(10)],
    ):
        out = ceber.analyze("MintZero")
    assert out["band"] == "PASS"
    assert out["details"]["overlap_count"] == 0
    assert out["details"]["overlap_pct"] == 0.0


# --- 4. No buyers found (Helius blank) -----------------------------------


def test_no_buyers_skipped(monkeypatch, tmp_ceber_db):
    ceber = _reload_ceber(
        monkeypatch,
        CEBER_ENABLED="true",
        CEBER_DB_PATH=tmp_ceber_db,
        CEBER_MIN_RUG_COHORTS="3",
        HELIUS_API_KEY="dummy",
    )
    _seed_cohorts(ceber, n_tokens=3)
    with mock.patch.object(ceber, "_fetch_early_buyers", return_value=[]):
        out = ceber.analyze("MintNoBuyers")
    assert out["band"] is None
    assert out["penalty"] == 0
    assert out["skipped_reason"] == "no_buyers_found"


# --- 5. Digest DB read path ---------------------------------------------


def test_digest_rugged_tokens_filters_correctly(monkeypatch, tmp_ceber_db, tmp_digest_db):
    """Digest fixture has 5 rugs + 2 survivors. We should see exactly 5."""
    ceber = _reload_ceber(
        monkeypatch,
        CEBER_ENABLED="true",
        CEBER_DB_PATH=tmp_ceber_db,
        DIGEST_DB_PATH=tmp_digest_db,
        CEBER_RUG_PCT_THRESHOLD="-80",
        CEBER_RUG_MIN_AGE_HOURS="24",
    )
    rugs = ceber._digest_rugged_tokens(limit=100)
    assert len(rugs) == 5
    for _, token in rugs:
        assert token.startswith("RUG")


def test_digest_missing_returns_empty(monkeypatch, tmp_ceber_db):
    ceber = _reload_ceber(
        monkeypatch,
        CEBER_ENABLED="true",
        CEBER_DB_PATH=tmp_ceber_db,
        DIGEST_DB_PATH="/nonexistent/path/digest.db",
    )
    assert ceber._digest_rugged_tokens() == []


def test_digest_unset_returns_empty(monkeypatch, tmp_ceber_db):
    ceber = _reload_ceber(
        monkeypatch,
        CEBER_ENABLED="true",
        CEBER_DB_PATH=tmp_ceber_db,
    )
    assert ceber._digest_rugged_tokens() == []


# --- 6. Cohort ingest is idempotent --------------------------------------


def test_ingest_idempotent(monkeypatch, tmp_ceber_db, tmp_digest_db):
    ceber = _reload_ceber(
        monkeypatch,
        CEBER_ENABLED="true",
        CEBER_DB_PATH=tmp_ceber_db,
        DIGEST_DB_PATH=tmp_digest_db,
        HELIUS_API_KEY="dummy",
        CEBER_BUYERS_PER_TOKEN="5",
    )

    # Helius mock: every token returns 5 unique wallets prefixed with its addr.
    def fake_fetch(mint: str, n: int) -> List[str]:
        return [f"{mint[:6]}_w{i}" for i in range(n)]

    with mock.patch.object(ceber, "_fetch_early_buyers", side_effect=fake_fetch):
        first = ceber.ingest_rugged_cohorts(limit=100)
        second = ceber.ingest_rugged_cohorts(limit=100)

    assert first["considered"] == 5
    assert first["newly_recorded"] == 5
    assert second["considered"] == 5
    assert second["newly_recorded"] == 0
    assert second["skipped"] == 5
    # And the DB has exactly 5 distinct rug tokens.
    assert ceber._count_rug_cohorts() == 5


def test_ingest_skips_when_helius_blank(monkeypatch, tmp_ceber_db, tmp_digest_db):
    """If Helius returns [], the token must NOT be marked as classified —
    so a future ingest can retry it once the API recovers."""
    ceber = _reload_ceber(
        monkeypatch,
        CEBER_ENABLED="true",
        CEBER_DB_PATH=tmp_ceber_db,
        DIGEST_DB_PATH=tmp_digest_db,
        HELIUS_API_KEY="dummy",
    )
    with mock.patch.object(ceber, "_fetch_early_buyers", return_value=[]):
        out = ceber.ingest_rugged_cohorts(limit=100)
    assert out["newly_recorded"] == 0
    assert out["skipped"] == 5
    assert ceber._count_rug_cohorts() == 0


# --- 7. Cache behaviour --------------------------------------------------


def test_analyze_caches_result(monkeypatch, tmp_ceber_db):
    ceber = _reload_ceber(
        monkeypatch,
        CEBER_ENABLED="true",
        CEBER_DB_PATH=tmp_ceber_db,
        CEBER_MIN_RUG_COHORTS="3",
        HELIUS_API_KEY="dummy",
        CEBER_BUYERS_PER_TOKEN="5",
    )
    _seed_cohorts(ceber, n_tokens=3, wallets_per_token=5)
    call_count = {"n": 0}

    def counting_fetch(mint: str, n: int) -> List[str]:
        call_count["n"] += 1
        return ["fresh_a", "fresh_b", "fresh_c", "fresh_d", "fresh_e"]

    with mock.patch.object(ceber, "_fetch_early_buyers", side_effect=counting_fetch):
        ceber.analyze("MintCache")
        ceber.analyze("MintCache")
        ceber.analyze("MintCache")
    assert call_count["n"] == 1  # cached on 2nd and 3rd call


# --- 8. Helius parsing (live-shape mock) ---------------------------------


def test_fetch_early_buyers_parses_token_transfers(monkeypatch, tmp_ceber_db):
    """Feed a realistic Helius response shape, verify we pick out the
    first 3 distinct buy-side wallets in chronological order and skip
    same-tx senders (pool/AMM accounts)."""
    ceber = _reload_ceber(
        monkeypatch,
        CEBER_ENABLED="true",
        CEBER_DB_PATH=tmp_ceber_db,
        HELIUS_API_KEY="dummy",
    )
    mint = "MintXYZxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx"

    fake_helius_response = [
        # tx1 (oldest): pool W (sender) sends mint to alice (buyer)
        {
            "timestamp": 100,
            "tokenTransfers": [
                {"fromUserAccount": "POOL", "toUserAccount": "alice",
                 "mint": mint},
            ],
        },
        # tx2: pool to bob
        {
            "timestamp": 200,
            "tokenTransfers": [
                {"fromUserAccount": "POOL", "toUserAccount": "bob",
                 "mint": mint},
            ],
        },
        # tx3: pool to alice again (duplicate buyer — must dedupe)
        {
            "timestamp": 300,
            "tokenTransfers": [
                {"fromUserAccount": "POOL", "toUserAccount": "alice",
                 "mint": mint},
            ],
        },
        # tx4: pool to charlie + unrelated mint transfer (must ignore)
        {
            "timestamp": 400,
            "tokenTransfers": [
                {"fromUserAccount": "POOL", "toUserAccount": "charlie",
                 "mint": mint},
                {"fromUserAccount": "someone", "toUserAccount": "other",
                 "mint": "OTHER_MINT"},
            ],
        },
        # tx5: pool→pool transfer of the mint (must skip — sender=receiver pattern)
        {
            "timestamp": 500,
            "tokenTransfers": [
                {"fromUserAccount": "POOLB", "toUserAccount": "POOLB",
                 "mint": mint},
            ],
        },
    ]

    class FakeResp:
        status_code = 200
        def json(self): return fake_helius_response

    class FakeClient:
        def __init__(self, **kw): pass
        def __enter__(self): return self
        def __exit__(self, *a): pass
        def get(self, url, params=None): return FakeResp()

    with mock.patch.object(ceber.httpx, "Client", FakeClient):
        buyers = ceber._fetch_early_buyers(mint, 3)

    assert buyers == ["alice", "bob", "charlie"]


def test_fetch_early_buyers_no_api_key(monkeypatch, tmp_ceber_db):
    ceber = _reload_ceber(
        monkeypatch,
        CEBER_ENABLED="true",
        CEBER_DB_PATH=tmp_ceber_db,
    )
    # No HELIUS_API_KEY set → empty list, no HTTP call attempted.
    assert ceber._fetch_early_buyers("MintAnything", 10) == []


def test_fetch_early_buyers_http_error(monkeypatch, tmp_ceber_db):
    ceber = _reload_ceber(
        monkeypatch,
        CEBER_ENABLED="true",
        CEBER_DB_PATH=tmp_ceber_db,
        HELIUS_API_KEY="dummy",
    )

    class FailingClient:
        def __init__(self, **kw): pass
        def __enter__(self): return self
        def __exit__(self, *a): pass
        def get(self, url, params=None):
            import httpx
            raise httpx.HTTPError("boom")

    with mock.patch.object(ceber.httpx, "Client", FailingClient):
        assert ceber._fetch_early_buyers("MintAnything", 10) == []


# --- 9. SQLite robustness ------------------------------------------------


def test_record_cohort_dedups(monkeypatch, tmp_ceber_db):
    ceber = _reload_ceber(
        monkeypatch,
        CEBER_ENABLED="true",
        CEBER_DB_PATH=tmp_ceber_db,
    )
    ceber._record_rug_cohort("TOKEN_A", ["w1", "w2", "w3"])
    ceber._record_rug_cohort("TOKEN_A", ["w1", "w4"])  # dup w1 should be ignored
    ceber._record_rug_cohort("TOKEN_B", ["w1", "w5"])
    # Wallet w1 appears in BOTH tokens.
    hits = ceber._wallets_in_rug_cohorts(["w1", "w99"])
    assert sorted(hits["w1"]) == ["TOKEN_A", "TOKEN_B"]
    assert "w99" not in hits
    assert ceber._count_rug_cohorts() == 2
