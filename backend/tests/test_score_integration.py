"""
Tests for compute_risk after baking F2/F3 features into the score.

Verifies:
  * Volume Authenticity check is added with correct weight & status mapping.
  * Honeypot, Bundle, and LP Burn now use FIXED weight 15 (denominator stable
    regardless of outcome).
  * A clean token earns 100, a token failing every new check is correctly
    docked, max_score never exceeds the sum of fixed weights.

Run with:
    cd backend && python3 -m tests.test_score_integration
"""
from __future__ import annotations

import os
import sys
import traceback

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from services.scanner import compute_risk  # noqa: E402


# Skip the network-touching honeypot helper by injecting a payload-shaped dict
# directly. compute_risk imports honeypot_check_payload at runtime; we monkey
# the function once.
def _patch_honeypot():
    from services import honeypot

    def fake_payload(hp):
        # hp is whatever we put under report["honeypot"].
        return {"status": hp.get("status", "pass"), "detail": hp.get("detail", "ok")}

    honeypot.honeypot_check_payload = fake_payload


_patch_honeypot()

# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

CLEAN_REPORT = {
    "mint_info": {"mint_authority": None, "freeze_authority": None, "supply": 1_000_000},
    "metadata": {"exists": True, "is_mutable": False},
    "holders": [{"amount": "1000"} for _ in range(20)],  # supply 1M, 20 * 1k = 20k -> top10 = 10k => 1%
    "jupiter": {"audit": {"devMints": 0}},
    "dexscreener": {"total_liquidity_usd": 250_000},
    "lp_burn": {"available": True, "burned_pct": 99, "locked_pct": 0, "unlocked_pct": 1, "detail": "99% burned"},
    "deployer": {"deployer": "Dev1"},
    "deployer_history": {"initialize_mint_in_sample": 0},
    "honeypot": {"status": "pass", "detail": "sells succeed"},
    "volume_authenticity": {
        "ok": True,
        "band": "organic",
        "score": 9,
        "confidence": "high",
        "sample": {"swaps_inspected": 200, "unique_signers": 178},
    },
    "bundles": {"status": "OK", "avg_bri": 5, "high_clusters": 0, "risky_supply_pct": 1},
}

DIRTY_REPORT = {
    "mint_info": {"mint_authority": None, "freeze_authority": None, "supply": 1_000_000},
    "metadata": {"exists": True, "is_mutable": False},
    "holders": [{"amount": "1000"} for _ in range(20)],
    "jupiter": {"audit": {"devMints": 0}},
    "dexscreener": {"total_liquidity_usd": 250_000},
    "lp_burn": {"available": True, "burned_pct": 99, "locked_pct": 0, "unlocked_pct": 1, "detail": "99% burned"},
    "deployer": {"deployer": "Dev1"},
    "deployer_history": {"initialize_mint_in_sample": 0},
    # All three new/normalized risk checks fail:
    "honeypot": {"status": "fail", "detail": "sells fail"},
    "volume_authenticity": {
        "ok": True, "band": "likely_wash", "score": 92, "confidence": "high",
        "sample": {"swaps_inspected": 200, "unique_signers": 8},
    },
    "bundles": {"status": "OK", "avg_bri": 80, "high_clusters": 5, "risky_supply_pct": 25},
}


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _check(checks, key):
    for c in checks:
        if c["id"] == key:
            return c
    return None


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------

def test_clean_token_scores_100():
    out = compute_risk(CLEAN_REPORT)
    assert out["score"] == 100, f"clean token expected 100, got {out['score']}"
    va = _check(out["checks"], "volume_authenticity")
    assert va is not None and va["status"] == "pass" and va["weight"] == 15, va


def test_dirty_token_loses_three_x_15_points():
    """Honeypot + VA + Bundle all fail. Each is now worth 15. Total docking
    relative to clean = 45 / max_score. We can't predict the exact percentage
    (depends on whether `metadata` is treated as mutable etc.), but we know
    the dirty token must lose at least 30 points relative to the clean one.
    """
    clean = compute_risk(CLEAN_REPORT)["score"]
    dirty = compute_risk(DIRTY_REPORT)["score"]
    assert clean - dirty >= 30, f"expected >=30pt drop, got clean={clean} dirty={dirty}"


def test_volume_authenticity_warn_for_unknown_band():
    report = dict(CLEAN_REPORT)
    report["volume_authenticity"] = {
        "ok": True, "band": "unknown", "score": 35, "confidence": "low",
        "sample": {"swaps_inspected": 22, "unique_signers": 14},
    }
    out = compute_risk(report)
    va = _check(out["checks"], "volume_authenticity")
    assert va["status"] == "warn", va
    assert va["weight"] == 15, va


def test_volume_authenticity_skipped_doesnt_move_score():
    """When VA is unavailable, it must NOT penalize the token."""
    report = dict(CLEAN_REPORT)
    report["volume_authenticity"] = {"ok": False, "skipped_reason": "too few swaps"}
    out = compute_risk(report)
    # Should still be 100 — skipped check has weight 0.
    assert out["score"] == 100, out["score"]


def test_volume_authenticity_missing_doesnt_break():
    """Legacy reports with no VA field should still scan cleanly."""
    report = dict(CLEAN_REPORT)
    report.pop("volume_authenticity", None)
    out = compute_risk(report)
    assert out["score"] == 100, out["score"]
    va = _check(out["checks"], "volume_authenticity")
    assert va is None  # not added when payload is missing entirely


def test_fixed_weights_for_normalized_checks():
    """Honeypot, Bundle and LP burn must always carry weight 15 regardless of
    their status — that was the whole point of the normalization."""
    for report in (CLEAN_REPORT, DIRTY_REPORT):
        out = compute_risk(report)
        for key in ("honeypot", "bundle_coordination", "lp_burn"):
            c = _check(out["checks"], key)
            assert c is not None, f"{key} missing"
            assert c["weight"] == 15, f"{key} weight {c['weight']} != 15"


# ---------------------------------------------------------------------------
# Driver
# ---------------------------------------------------------------------------

# ---------------------------------------------------------------------------
# Risk-modifier tests (F1 BCVS + future F2/F4)
#
# Invariant: when `risk_modifiers` is empty or every modifier has penalty=0,
# compute_risk's `score` MUST equal `base_score` (no behaviour change vs the
# legacy contract).
# ---------------------------------------------------------------------------

def test_no_modifiers_score_equals_base_score():
    out = compute_risk(CLEAN_REPORT)
    assert out["score"] == out["base_score"], out
    assert out["modifier_penalty"] == 0, out
    assert out["score"] == 100, out["score"]
    assert out["risk_modifiers"] == {}, out["risk_modifiers"]

def test_disabled_modifier_does_not_move_score():
    report = dict(CLEAN_REPORT)
    report["risk_modifiers"] = {
        "bcvs": {"enabled": False, "penalty": 0, "skipped_reason": "disabled"}
    }
    out = compute_risk(report)
    assert out["score"] == 100, out
    assert out["modifier_penalty"] == 0, out

def test_fail_modifier_subtracts_penalty():
    report = dict(CLEAN_REPORT)
    report["risk_modifiers"] = {
        "bcvs": {"enabled": True, "ok": True, "band": "FAIL", "penalty": 15}
    }
    out = compute_risk(report)
    assert out["base_score"] == 100, out
    assert out["modifier_penalty"] == 15, out
    assert out["score"] == 85, out
    # Tier should still be Good since 85 ≥ 80.
    assert out["label"] == "Good", out

def test_warn_modifier_subtracts_partial_penalty():
    report = dict(CLEAN_REPORT)
    report["risk_modifiers"] = {
        "bcvs": {"enabled": True, "ok": True, "band": "WARN", "penalty": 7}
    }
    out = compute_risk(report)
    assert out["score"] == 93, out

def test_modifier_cannot_drive_score_below_zero():
    report = dict(CLEAN_REPORT)
    report["risk_modifiers"] = {
        "bcvs":  {"enabled": True, "ok": True, "band": "FAIL", "penalty": 60},
        "msis":  {"enabled": True, "ok": True, "band": "fail", "penalty": 60},
    }
    out = compute_risk(report)
    assert out["score"] == 0, out
    assert out["label"] == "Danger", out

def test_modifier_garbage_penalty_is_ignored():
    report = dict(CLEAN_REPORT)
    report["risk_modifiers"] = {
        "bcvs": {"enabled": True, "penalty": "oops"}
    }
    out = compute_risk(report)
    # Garbage int conversion → modifier penalty 0, score unchanged.
    assert out["score"] == 100, out

def test_modifier_non_dict_value_is_ignored():
    report = dict(CLEAN_REPORT)
    report["risk_modifiers"] = {"bcvs": "not a dict"}  # type: ignore[dict-item]
    out = compute_risk(report)
    assert out["score"] == 100, out


# --- F2 CEBER-specific integration ---------------------------------------

def test_ceber_fail_subtracts_penalty():
    """CEBER alone, FAIL band → -15."""
    report = dict(CLEAN_REPORT)
    report["risk_modifiers"] = {
        "ceber": {"enabled": True, "ok": False, "band": "FAIL", "penalty": 15},
    }
    out = compute_risk(report)
    assert out["base_score"] == 100, out
    assert out["modifier_penalty"] == 15, out
    assert out["score"] == 85, out
    # CEBER payload must survive untouched into the response.
    assert out["risk_modifiers"]["ceber"]["band"] == "FAIL", out


def test_ceber_skipped_does_not_move_score():
    """insufficient_history / no_buyers_found → penalty 0."""
    report = dict(CLEAN_REPORT)
    report["risk_modifiers"] = {
        "ceber": {
            "enabled": True, "ok": True, "band": None,
            "penalty": 0, "skipped_reason": "insufficient_history",
        },
    }
    out = compute_risk(report)
    assert out["score"] == 100, out
    assert out["modifier_penalty"] == 0, out


def test_bcvs_plus_ceber_penalties_stack():
    """BCVS FAIL (-15) + CEBER WARN (-7) → base 100 → score 78."""
    report = dict(CLEAN_REPORT)
    report["risk_modifiers"] = {
        "bcvs":  {"enabled": True, "ok": False, "band": "FAIL", "penalty": 15},
        "ceber": {"enabled": True, "ok": False, "band": "WARN", "penalty": 7},
    }
    out = compute_risk(report)
    assert out["base_score"] == 100, out
    assert out["modifier_penalty"] == 22, out
    assert out["score"] == 78, out
    # 78 is the Warning band (50-79).
    assert out["label"] == "Warning", out


def test_ceber_disabled_does_not_move_score():
    report = dict(CLEAN_REPORT)
    report["risk_modifiers"] = {
        "ceber": {
            "enabled": False, "ok": True, "band": None,
            "penalty": 0, "skipped_reason": "disabled",
        },
    }
    out = compute_risk(report)
    assert out["score"] == 100, out


# --- F4 MSIS-specific integration ----------------------------------------

def test_msis_fail_subtracts_penalty():
    """MSIS alone, FAIL band (≥3 sandwich incidents) → -10."""
    report = dict(CLEAN_REPORT)
    report["risk_modifiers"] = {
        "msis": {
            "enabled": True, "ok": False, "band": "FAIL", "penalty": 10,
            "details": {"incidents": 3, "txs_inspected": 100},
        },
    }
    out = compute_risk(report)
    assert out["base_score"] == 100, out
    assert out["modifier_penalty"] == 10, out
    assert out["score"] == 90, out
    assert out["risk_modifiers"]["msis"]["band"] == "FAIL", out


def test_msis_warn_subtracts_partial_penalty():
    """MSIS WARN (≥1 incident) → -5."""
    report = dict(CLEAN_REPORT)
    report["risk_modifiers"] = {
        "msis": {"enabled": True, "ok": False, "band": "WARN", "penalty": 5},
    }
    out = compute_risk(report)
    assert out["score"] == 95, out
    assert out["label"] == "Good", out


def test_msis_skipped_does_not_move_score():
    """no_helius_key / no_swaps_found / no_clean_swaps → penalty 0."""
    report = dict(CLEAN_REPORT)
    report["risk_modifiers"] = {
        "msis": {
            "enabled": True, "ok": True, "band": None,
            "penalty": 0, "skipped_reason": "no_swaps_found",
        },
    }
    out = compute_risk(report)
    assert out["score"] == 100, out


def test_msis_disabled_does_not_move_score():
    report = dict(CLEAN_REPORT)
    report["risk_modifiers"] = {
        "msis": {
            "enabled": False, "ok": True, "band": None,
            "penalty": 0, "skipped_reason": "disabled",
        },
    }
    out = compute_risk(report)
    assert out["score"] == 100, out


def test_bcvs_plus_ceber_plus_msis_penalties_stack():
    """All three modifiers firing simultaneously stack additively.

    BCVS FAIL (-15) + CEBER WARN (-7) + MSIS FAIL (-10) = -32 → base 100
    becomes 68 (Warning tier). Confirms the registry handles 3 modifiers
    at once and that MSIS plays nicely with both F1 and F2.
    """
    report = dict(CLEAN_REPORT)
    report["risk_modifiers"] = {
        "bcvs":  {"enabled": True, "ok": False, "band": "FAIL", "penalty": 15},
        "ceber": {"enabled": True, "ok": False, "band": "WARN", "penalty": 7},
        "msis":  {"enabled": True, "ok": False, "band": "FAIL", "penalty": 10},
    }
    out = compute_risk(report)
    assert out["base_score"] == 100, out
    assert out["modifier_penalty"] == 32, out
    assert out["score"] == 68, out
    assert out["label"] == "Warning", out
    # All three payloads survive untouched.
    for key in ("bcvs", "ceber", "msis"):
        assert key in out["risk_modifiers"], (key, out["risk_modifiers"])


# ---------------------------------------------------------------------------
# B9 (F10/F11/F16): LP-unverifiable neutrality + coverage transparency
# ---------------------------------------------------------------------------

def test_lp_unverifiable_is_neutral_not_half_credit():
    """An unverifiable LP status must be `unknown` weight 0 (no credit), not a
    half-credit `warn` weight 15."""
    report = dict(CLEAN_REPORT)
    report["lp_burn"] = {"available": False}
    out = compute_risk(report)
    lp = _check(out["checks"], "lp_burn")
    assert lp is not None, out
    assert lp["status"] == "unknown", lp
    assert lp["weight"] == 0, lp


def test_lp_unverifiable_does_not_inflate_clean_score():
    """Dropping LP verification should not LOWER the score below 100 (weight 0
    keeps it out of the denominator) — and must not raise it either."""
    report = dict(CLEAN_REPORT)
    report["lp_burn"] = {"available": False}
    out = compute_risk(report)
    assert out["score"] == 100, out


def test_coverage_full_when_all_checks_have_data():
    out = compute_risk(CLEAN_REPORT)
    assert out["coverage"] == 1.0, out["coverage"]


def test_coverage_drops_when_dimensions_unknown():
    """Knock out LP (unverifiable) + metadata (missing) + VA (skipped). Coverage
    must drop below 1.0 by exactly their share of the full intended weight."""
    report = dict(CLEAN_REPORT)
    report["lp_burn"] = {"available": False}          # 15 of 135
    report["metadata"] = {"exists": False}            # 10 of 135
    report["volume_authenticity"] = {"ok": False, "skipped_reason": "too few swaps"}  # 15 of 135
    out = compute_risk(report)
    assert out["coverage"] < 1.0, out["coverage"]
    # Full intended weight across the 10 attempted checks = 140. LP (15),
    # metadata (10) and VA (15) come back unknown → verified = 140-40 = 100.
    assert abs(out["coverage"] - round(100 / 140, 3)) < 0.01, out["coverage"]


def test_coverage_is_additive_and_does_not_change_score():
    """Coverage is transparency only — the score for a fully-covered clean
    token is unchanged and `coverage` is just an extra key."""
    out = compute_risk(CLEAN_REPORT)
    assert out["score"] == out["base_score"] == 100, out
    assert "coverage" in out, out


TESTS = [
    test_clean_token_scores_100,
    test_dirty_token_loses_three_x_15_points,
    test_lp_unverifiable_is_neutral_not_half_credit,
    test_lp_unverifiable_does_not_inflate_clean_score,
    test_coverage_full_when_all_checks_have_data,
    test_coverage_drops_when_dimensions_unknown,
    test_coverage_is_additive_and_does_not_change_score,
    test_volume_authenticity_warn_for_unknown_band,
    test_volume_authenticity_skipped_doesnt_move_score,
    test_volume_authenticity_missing_doesnt_break,
    test_fixed_weights_for_normalized_checks,
    test_no_modifiers_score_equals_base_score,
    test_disabled_modifier_does_not_move_score,
    test_fail_modifier_subtracts_penalty,
    test_warn_modifier_subtracts_partial_penalty,
    test_modifier_cannot_drive_score_below_zero,
    test_modifier_garbage_penalty_is_ignored,
    test_modifier_non_dict_value_is_ignored,
    test_ceber_fail_subtracts_penalty,
    test_ceber_skipped_does_not_move_score,
    test_bcvs_plus_ceber_penalties_stack,
    test_ceber_disabled_does_not_move_score,
    test_msis_fail_subtracts_penalty,
    test_msis_warn_subtracts_partial_penalty,
    test_msis_skipped_does_not_move_score,
    test_msis_disabled_does_not_move_score,
    test_bcvs_plus_ceber_plus_msis_penalties_stack,
]


def main():
    print("Running compute_risk integration tests...")
    failed = 0
    for t in TESTS:
        try:
            t()
            print(f"  \u2714 {t.__name__}")
        except Exception:
            failed += 1
            print(f"  \u2718 {t.__name__}")
            traceback.print_exc()
    if failed:
        print(f"\n{failed} test(s) FAILED")
        sys.exit(1)
    print("\nALL TESTS PASSED \u2713")


if __name__ == "__main__":
    main()
