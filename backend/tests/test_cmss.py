"""Unit tests for services.cmss (CMSS / F3 — Copycat Mint Similarity Score).

Covers the pure-function surface:
  * normalize() strips emoji/punctuation
  * levenshtein / jaro / jaro_winkler against known reference values
  * looks_like_copycat short-circuits (exact match, too short)
  * analyze() with CMSS_ENABLED=false short-circuits
  * analyze() flags FAIL on trending-list mimicry (injected cache)
  * analyze() WARNs on digest-history mimicry (injected cache + history)
  * analyze() PASSes when no name/symbol is close enough

Run with:
    cd backend && python3 -m tests.test_cmss
"""
from __future__ import annotations

import os
import sys
import traceback
from typing import List

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from services import cmss  # noqa: E402

# ---------------------------------------------------------------------------
# Normalisation
# ---------------------------------------------------------------------------

def test_normalize_lowercase_alphanum():
    assert cmss.normalize("PEPE-2.0") == "pepe20"

def test_normalize_strips_unicode_punct():
    assert cmss.normalize("$WIF 🐕") == "wif"

def test_normalize_none_or_empty():
    assert cmss.normalize(None) == ""
    assert cmss.normalize("") == ""
    assert cmss.normalize("!@#") == ""

# ---------------------------------------------------------------------------
# Levenshtein
# ---------------------------------------------------------------------------

def test_levenshtein_equal():
    assert cmss.levenshtein("pepe", "pepe") == 0

def test_levenshtein_known_distances():
    assert cmss.levenshtein("pepe", "pepi") == 1
    assert cmss.levenshtein("pepe", "pep") == 1
    assert cmss.levenshtein("kitten", "sitting") == 3

def test_levenshtein_empty():
    assert cmss.levenshtein("", "abc") == 3
    assert cmss.levenshtein("abc", "") == 3

# ---------------------------------------------------------------------------
# Jaro / Jaro-Winkler
# ---------------------------------------------------------------------------

def test_jaro_identical():
    assert cmss.jaro("abc", "abc") == 1.0

def test_jaro_disjoint():
    assert cmss.jaro("abc", "xyz") == 0.0

def test_jaro_winkler_prefix_boost():
    # JW boosts when shared prefix exists
    jw = cmss.jaro_winkler("dwayne", "duane")
    assert jw > 0.84, jw

def test_jaro_winkler_empty():
    assert cmss.jaro_winkler("", "abc") == 0.0

# ---------------------------------------------------------------------------
# looks_like_copycat
# ---------------------------------------------------------------------------

def test_copycat_exact_match_not_flagged():
    hit, _, _ = cmss.looks_like_copycat("pepe", "pepe")
    assert not hit

def test_copycat_too_short_not_flagged():
    # min_name_len=4 by default
    hit, _, _ = cmss.looks_like_copycat("doge", "dog")
    assert not hit

def test_copycat_levenshtein_hit():
    # one-char edit distance, both >= MIN_NAME_LEN
    hit, method, score = cmss.looks_like_copycat("pepe", "pepi")
    assert hit
    assert method == "levenshtein"
    assert score == 1.0

def test_copycat_jw_hit_close_strings():
    # well below LEV_MAX=2 but very high JW similarity
    hit, method, _ = cmss.looks_like_copycat("dwayne", "duane")
    # First gate is Levenshtein <= 2; "dwayne" vs "duane" is 2 edits.
    # Either levenshtein or jaro_winkler should fire — accept either.
    assert hit
    assert method in ("levenshtein", "jaro_winkler")

def test_copycat_distant_not_flagged():
    hit, _, _ = cmss.looks_like_copycat("bonk", "shibainu")
    assert not hit

# ---------------------------------------------------------------------------
# analyze() — env-gated short-circuit
# ---------------------------------------------------------------------------

def test_analyze_disabled_returns_zero_penalty():
    orig = cmss.ENABLED
    cmss.ENABLED = False
    try:
        r = cmss.analyze("FakeMint", name="Pepe", symbol="PEPE")
        assert r["enabled"] is False
        assert r["penalty"] == 0
        assert r["skipped_reason"] == "disabled"
        assert r["ok"] is True
    finally:
        cmss.ENABLED = orig

def test_analyze_no_name_or_symbol_skipped():
    cmss.clear_cache_for_tests()
    orig = cmss.ENABLED
    cmss.ENABLED = True
    try:
        r = cmss.analyze("FakeMint", name=None, symbol=None)
        assert r["enabled"] is True
        assert r["penalty"] == 0
        assert r["skipped_reason"] == "no_name_symbol"
        assert r["ok"] is True
    finally:
        cmss.ENABLED = orig

# ---------------------------------------------------------------------------
# analyze() — trending-list hit (FAIL) via injected cache
# ---------------------------------------------------------------------------

def _patch_digest_history(monkey_value: List[dict]):
    """Replace _fetch_recent_alert_names with a stub returning monkey_value."""
    cmss._fetch_recent_alert_names = lambda: list(monkey_value)  # type: ignore[assignment]

def test_analyze_trending_fail():
    cmss.clear_cache_for_tests()
    orig_enabled = cmss.ENABLED
    orig_history = cmss._fetch_recent_alert_names
    cmss.ENABLED = True
    cmss._set_trending_cache_for_tests([
        {"name": "Pepe", "symbol": "PEPE"},
    ])
    _patch_digest_history([])
    try:
        # Candidate mimics PEPE → trending FAIL.
        r = cmss.analyze("FakeMint", name="Pepi", symbol="PEPI")
        assert r["enabled"] is True
        assert r["band"] == "FAIL", r
        assert r["penalty"] == cmss.PENALTY_FAIL
        assert r["details"]["matched"]["source"] == "dexscreener_boosts"
        assert r["ok"] is False
    finally:
        cmss.ENABLED = orig_enabled
        cmss._fetch_recent_alert_names = orig_history  # type: ignore[assignment]
        cmss.clear_cache_for_tests()

def test_analyze_history_warn():
    cmss.clear_cache_for_tests()
    orig_enabled = cmss.ENABLED
    orig_history = cmss._fetch_recent_alert_names
    cmss.ENABLED = True
    # Empty trending — only the digest history should fire.
    cmss._set_trending_cache_for_tests([])
    _patch_digest_history([
        {"name": "MoonCat", "symbol": "MOONCAT"},
    ])
    try:
        r = cmss.analyze("FakeMint", name="MoonCatt", symbol="MOONCATT")
        assert r["enabled"] is True
        assert r["band"] == "WARN", r
        assert r["penalty"] == cmss.PENALTY_WARN
        assert r["details"]["matched"]["source"] == "digest_recent_alerts"
        assert r["ok"] is False
    finally:
        cmss.ENABLED = orig_enabled
        cmss._fetch_recent_alert_names = orig_history  # type: ignore[assignment]
        cmss.clear_cache_for_tests()

def test_analyze_pass_no_match():
    cmss.clear_cache_for_tests()
    orig_enabled = cmss.ENABLED
    orig_history = cmss._fetch_recent_alert_names
    cmss.ENABLED = True
    cmss._set_trending_cache_for_tests([
        {"name": "Pepe", "symbol": "PEPE"},
        {"name": "Bonk", "symbol": "BONK"},
    ])
    _patch_digest_history([
        {"name": "MoonCat", "symbol": "MOONCAT"},
    ])
    try:
        r = cmss.analyze("FakeMint", name="QuantumZebra", symbol="QZBRA")
        assert r["band"] == "PASS", r
        assert r["penalty"] == 0
        assert r["ok"] is True
        assert r["details"]["matched"] is None
        assert r["details"]["trending_size"] == 2
        assert r["details"]["history_size"] == 1
    finally:
        cmss.ENABLED = orig_enabled
        cmss._fetch_recent_alert_names = orig_history  # type: ignore[assignment]
        cmss.clear_cache_for_tests()

def test_analyze_exact_match_passes():
    # Re-listing a known token (exact name) must NOT be flagged copycat.
    cmss.clear_cache_for_tests()
    orig_enabled = cmss.ENABLED
    orig_history = cmss._fetch_recent_alert_names
    cmss.ENABLED = True
    cmss._set_trending_cache_for_tests([
        {"name": "Pepe", "symbol": "PEPE"},
    ])
    _patch_digest_history([])
    try:
        r = cmss.analyze("FakeMint", name="Pepe", symbol="PEPE")
        assert r["band"] == "PASS", r
        assert r["penalty"] == 0
    finally:
        cmss.ENABLED = orig_enabled
        cmss._fetch_recent_alert_names = orig_history  # type: ignore[assignment]
        cmss.clear_cache_for_tests()

# ---------------------------------------------------------------------------
# Test runner
# ---------------------------------------------------------------------------

TESTS = [
    test_normalize_lowercase_alphanum,
    test_normalize_strips_unicode_punct,
    test_normalize_none_or_empty,
    test_levenshtein_equal,
    test_levenshtein_known_distances,
    test_levenshtein_empty,
    test_jaro_identical,
    test_jaro_disjoint,
    test_jaro_winkler_prefix_boost,
    test_jaro_winkler_empty,
    test_copycat_exact_match_not_flagged,
    test_copycat_too_short_not_flagged,
    test_copycat_levenshtein_hit,
    test_copycat_jw_hit_close_strings,
    test_copycat_distant_not_flagged,
    test_analyze_disabled_returns_zero_penalty,
    test_analyze_no_name_or_symbol_skipped,
    test_analyze_trending_fail,
    test_analyze_history_warn,
    test_analyze_pass_no_match,
    test_analyze_exact_match_passes,
]


def main():
    print("Running CMSS tests...")
    failed = 0
    for t in TESTS:
        try:
            t()
            print(f"  ✔ {t.__name__}")
        except Exception:
            failed += 1
            print(f"  ✘ {t.__name__}")
            traceback.print_exc()
    if failed:
        print(f"\n{failed} test(s) FAILED")
        sys.exit(1)
    print(f"\nALL {len(TESTS)} TESTS PASSED ✓")


if __name__ == "__main__":
    main()
